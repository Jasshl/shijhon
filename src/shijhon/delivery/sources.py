"""The user's add-ons: order, enablement, network reach, limits, cooldowns, diagnostics.

Each add-on has a name, which people see and may change, and a key (``addon_key``), given
when it is added and never changed: its catalog's items are tagged with the key, and
references to its catalog name it. The setting that names an add-on (the catalog's add-on)
names it by its name: a rename on the dashboard changes it with it.

The plan: the add-ons are asked in their order, in steps (``step``: add-ons next to each
other in the list, among those asked for audio, with one step start together - one that
is off or a catalog only between them does not part them); an add-on's ``step_seconds`` is
its step's time (its add-ons share one): when the next step's add-ons join a play's start.
Its ``budget_seconds`` is its time when nobody waits (a download, a song prepared ahead),
asked alone; ``slow_after`` its own measure of slow (times its usual time)."""

from __future__ import annotations

import json
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any

import aiosqlite
import anyio
import httpx

from shijhon.config import AddonSettings
from shijhon.delivery.addon import Addon, addon_key
from shijhon.delivery.netpolicy import (
    Reach,
    Resolver,
    policy_client,
    refresh_tls,
    system_resolver,
)
from shijhon.delivery.pacing import AddonPace, Limits, Paces, origin
from shijhon.store import Store

if TYPE_CHECKING:
    from shijhon.notifications import Notices

log = logging.getLogger(__name__)

RECENT_ATTEMPTS = 50  # a source's attempts kept for ordering the fallbacks
USUAL_STARTS = 20  # an add-on's usual time is the middle of its latest starts' with audio
MEASURED_SECONDS = 7 * 86400.0  # ... within this age
SAVE_SECONDS = 60.0  # attempts are written to the database this often (and at a stop)
MAX_UNSAVED = 5000  # attempts kept for the next write while the database refuses them
MAX_LIMIT = 1000  # the most an add-on's limit can be set to (requests a second, at once)


class NameTaken(ValueError):
    """Another add-on has this name."""


@dataclass(frozen=True)
class Attempt:
    """One attempt at a source at byte zero: what its availability check had said
    ("ready", "not now", or "-": it cannot tell, has no check, had not answered), whether
    its audio's first byte came, and the seconds it took (lookup, link and first byte, or
    until it failed or said it lacked the song)."""

    at: float  # monotonic
    answer: str
    delivered: bool
    seconds: float


@dataclass
class SourceStats:
    successes: int = 0  # first bytes of audio (a link alone is not a success)
    failures: int = 0
    last_latency: float | None = None
    last_success_at: float | None = None  # wall clock
    last_failure: str | None = None  # a short reason, never a URL
    last_failure_at: float | None = None  # wall clock
    failures_since_success: int = 0  # in a row, whatever the song
    # Of those, errors (an HTTP 5xx, no answer, a broken answer): the source's cooldown.
    errors_since_success: int = 0
    last_error_at: float = float("-inf")  # monotonic: errors far apart are not one run
    timeouts_since_delivery: int = 0  # timeouts in a row: its cooldown
    # Its recent attempts (Add-ons and Diagnostics show them).
    recent: deque[Attempt] = field(default_factory=lambda: deque(maxlen=RECENT_ATTEMPTS))


def usual_seconds(stats: SourceStats | None) -> float | None:
    """An add-on's usual time to first audio: the middle of its latest starts' that sent
    audio (``USUAL_STARTS``); None: none of them did."""
    recent = list(stats.recent)[-USUAL_STARTS:] if stats is not None else []
    times = sorted(attempt.seconds for attempt in recent if attempt.delivered)
    return times[len(times) // 2] if times else None


@dataclass(frozen=True)
class Attention:
    """What an add-on said it needs from its operator before it can answer again:
    ``kind`` "sign_in" (sign in or verify), with the add-on's own page for it when it named
    one (``url``), since when (wall clock)."""

    kind: str
    url: str | None
    since: float


@dataclass(frozen=True)
class StoredSource:
    """An add-on as stored, enabled or not (the dashboard's list)."""

    id: int
    name: str
    base_url: str = field(repr=False)  # often carries a key: never shown in full
    settings: dict[str, Any] = field(repr=False)
    enabled: bool
    position: int
    reach: Reach
    budget: float | None
    # Its own limits on what Shijhon sends it; None: the installation's.
    limits: Limits = field(default_factory=Limits)
    downloads: int | None = None
    preparations: int | None = None
    capacity_group: str = ""
    # The ``id`` its manifest named when the enabled add-on read it (None: not yet).
    identity: str | None = None
    key: str = ""  # fixed when it was added (``addon_key``): its catalog's identity
    step: int = 0  # its step of the plan (add-ons next to each other with one start together)
    step_seconds: float | None = None  # its step's time; None: the installation's
    slow_after: float | None = None  # its own "slow after"; None: the installation's


@dataclass
class Source:
    id: int
    name: str
    position: int
    reach: Reach
    addon: Addon
    http: httpx.AsyncClient
    stats: SourceStats = field(default_factory=SourceStats)
    # Its own time for a download (nobody waits: asked alone), e.g. for a worker that
    # prepares complete files; None: the installation's applies.
    budget: float | None = None
    downloads: int | None = None
    preparations: int | None = None
    capacity_group: str = ""
    key: str = ""  # fixed when it was added (``addon_key``): its catalog's identity
    # Its step of the plan: add-ons next to each other (among those asked for audio) with
    # one step start together.
    step: int = 0
    step_seconds: float | None = None  # its step's time; None: the installation's
    slow_after: float | None = None  # its own "slow after"; None: the installation's

    @property
    def pace(self) -> AddonPace | None:
        """Its limits on what Shijhon sends it: requests a second, audio openings at once -
        the add-on's own (``Addon.pace``: its address's until its manifest is read). None:
        none (tests)."""
        return self.addon.pace

    @property
    def streams(self) -> bool:
        """Whether it may deliver audio: not when its manifest, read, declares no
        ``stream`` (an add-on for its catalog only). One whose manifest is not known (not
        read yet, or unreadable) may: its attempt reads it."""
        known = self.addon.known
        return known is None or known.streams


class SourceRegistry:
    def __init__(
        self,
        store: Store,
        *,
        resolver: Resolver = system_resolver,
        clock: Callable[[], float] = time.monotonic,
        request_timeout: float = 10.0,
        retire_after: float = 1800.0,
        limits: Limits | None = None,
        cooldown_seconds: float | None = None,
    ) -> None:
        self.store = store
        self.resolver = resolver
        self.clock = clock
        self.request_timeout = request_timeout
        # What one add-on is sent in all: ``limits`` are the installation's, for an
        # add-on without its own. They belong to the add-on (its origin and manifest
        # ``id``), and outlive a changed configuration (a new list does not start with a
        # full allowance).
        self.paces = Paces() if limits is None else Paces(limits)
        if cooldown_seconds is not None:  # after a rate limit that names no time
            self.cool(cooldown_seconds)
        self._sources: dict[int, Source] | None = None
        self._cooldown: dict[int, float] = {}
        # What add-ons need from their operators (``needs``), and when a sign-in's passing
        # over ends (apart from cooldowns: ended with the need, a cooldown never with it).
        self._attention: dict[int, Attention] = {}
        self._signing_in: dict[int, float] = {}
        # Where a sign-in an add-on needs is reported, and that it no longer does
        # (``notifications.py``; None: nowhere).
        self.notices: Notices | None = None
        self._stats: dict[int, SourceStats] = {}
        self._rebuild = anyio.Lock()
        # Clients of replaced configurations stay open for pinned plays until this age.
        self.retire_after = retire_after
        self._retired: list[tuple[float, httpx.AsyncClient]] = []
        # Attempts recorded since the last write: (source, wall clock, answer, delivered,
        # seconds). The fallbacks' order is kept across restarts.
        self._unsaved: list[tuple[int, float, str, int, float]] = []
        self._limited: list[tuple[str, Limits]] = []  # the enabled add-ons' own limits
        self._listed: dict[int, Source] = {}  # the enabled add-ons last listed
        self._keys: dict[str, str] = {}  # the stored add-ons' keys by name, as last read
        self._held: set[str] = set()  # ... and every key held

    async def add(
        self,
        name: str,
        base_url: str,
        settings: dict[str, object] | None = None,
        *,
        reach: Reach = Reach.PUBLIC,
        enabled: bool = True,
        budget_seconds: float | None = None,
        limits: Limits | None = None,
        downloads: int | None = None,
        preparations: int | None = None,
        capacity_group: str = "",
        unique_name: bool = False,
        step: int | None = None,
        step_seconds: float | None = None,
        slow_after: float | None = None,
        also: Callable[[aiosqlite.Connection], Awaitable[None]] | None = None,
    ) -> int:
        """``step``: its step of the plan (default: a new last step)."""
        _times(budget_seconds, step_seconds, slow_after)
        own = _checked(limits or Limits())
        _capacity(downloads, preparations, capacity_group)
        async with self.store.transaction() as conn:
            if unique_name:
                cursor = await conn.execute("SELECT 1 FROM sources WHERE name=?", [name])
                if await cursor.fetchone():
                    raise ValueError("An add-on with this name is already in the list.")
            cursor = await conn.execute("SELECT COALESCE(MAX(position), 0) + 1 AS p FROM sources")
            row = await cursor.fetchone()
            position = int(row["p"]) if row else 1
            if step is None:
                cursor = await conn.execute("SELECT COALESCE(MAX(step), 0) + 1 AS s FROM sources")
                found = await cursor.fetchone()
                step = int(found["s"]) if found else 1
            key = await _free_key(conn, name)
            cursor = await conn.execute(
                "INSERT INTO sources (name, key, base_url, settings, enabled, position, reach,"
                " budget_seconds, requests_per_second, request_burst, audio_openings, created_at,"
                " downloads, preparations, capacity_group, step, step_seconds, slow_after)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    name,
                    key,
                    base_url,
                    json.dumps(settings or {}),
                    int(enabled),
                    position,
                    reach.value,
                    budget_seconds,
                    own.requests_per_second,
                    own.request_burst,
                    own.audio_openings,
                    time.time(),
                    downloads,
                    preparations,
                    capacity_group.strip(),
                    step,
                    step_seconds,
                    slow_after,
                ],
            )
            source_id = cursor.lastrowid or 0
            if also is not None:
                await also(conn)
        await self.invalidate()
        return source_id

    async def update(
        self,
        source_id: int,
        *,
        name: str | None = None,
        unique_name: bool = True,
        base_url: str | None = None,
        settings: dict[str, object] | None = None,
        reach: Reach | None = None,
        budget_seconds: float | None = None,
        clear_budget: bool = False,
        limits: Limits | None = None,
        downloads: int | None = None,
        preparations: int | None = None,
        capacity_group: str | None = None,
        clear_downloads: bool = False,
        clear_preparations: bool = False,
        step: int | None = None,
        step_seconds: float | None = None,
        clear_step_seconds: bool = False,
        slow_after: float | None = None,
        clear_slow_after: bool = False,
        also: Callable[[aiosqlite.Connection], Awaitable[None]] | None = None,
    ) -> None:
        """Change a source's configuration (the dashboard's edit). ``name``: another name -
        only the name changes, its key (its catalog, and every reference to it) stays;
        refused (``NameTaken``) when another add-on has it (``unique_name``: the file's list
        taking a name back, which a duplicate from before keys may still have). ``limits``:
        its own limits, all three (one left out goes back to the installation's). ``also``
        writes what must be saved with it or not at all, in the same transaction (the
        dashboard's marks of which settings may be shown: a secret is never stored without
        its mark; the settings that name a renamed add-on)."""
        _times(budget_seconds, step_seconds, slow_after)
        changes: dict[str, object] = {}
        _capacity(downloads, preparations, capacity_group or "")
        if downloads is not None or clear_downloads:
            changes["downloads"] = downloads
        if preparations is not None or clear_preparations:
            changes["preparations"] = preparations
        if capacity_group is not None:
            changes["capacity_group"] = capacity_group.strip()
        if limits is not None:
            own = _checked(limits)
            changes["requests_per_second"] = own.requests_per_second
            changes["request_burst"] = own.request_burst
            changes["audio_openings"] = own.audio_openings
        if base_url is not None:
            changes["base_url"] = base_url
        if settings is not None:
            changes["settings"] = json.dumps(settings)
        if reach is not None:
            changes["reach"] = reach.value
        if budget_seconds is not None or clear_budget:
            changes["budget_seconds"] = budget_seconds
        if name is not None:
            changes["name"] = name
        if step is not None:
            changes["step"] = step
        if step_seconds is not None or clear_step_seconds:
            changes["step_seconds"] = step_seconds
        if slow_after is not None or clear_slow_after:
            changes["slow_after"] = slow_after
        if changes or also is not None:
            assignments = ", ".join(f"{column} = ?" for column in changes)
            async with self.store.transaction() as conn:
                if name is not None and unique_name:
                    cursor = await conn.execute(
                        "SELECT 1 FROM sources WHERE name = ? AND id != ?", [name, source_id]
                    )
                    if await cursor.fetchone():
                        raise NameTaken("An add-on with this name is already in the list.")
                if changes:
                    await conn.execute(
                        f"UPDATE sources SET {assignments} WHERE id = ?",  # noqa: S608 - fixed columns
                        [*changes.values(), source_id],
                    )
                if also is not None:
                    await also(conn)
        if changes:
            if changes.keys() & {"base_url", "settings", "reach"}:
                self._fresh_start(source_id)  # a changed add-on: its old failures are past
            await self.invalidate()

    async def set_enabled(
        self,
        source_id: int,
        enabled: bool,
        *,
        also: Callable[[aiosqlite.Connection], Awaitable[None]] | None = None,
    ) -> None:
        await self.set_enabled_many({source_id: enabled}, also=also)

    async def set_enabled_many(
        self,
        changes: Mapping[int, bool],
        *,
        also: Callable[[aiosqlite.Connection], Awaitable[None]] | None = None,
    ) -> None:
        """Turn several add-ons on or off together: all of them, or none if it fails."""
        async with self.store.transaction() as conn:
            for source_id, enabled in changes.items():
                await conn.execute(
                    "UPDATE sources SET enabled = ? WHERE id = ?", [int(enabled), source_id]
                )
            if also is not None:
                await also(conn)
        for source_id, enabled in changes.items():
            if enabled:
                self._fresh_start(source_id)
        await self.invalidate()

    def _fresh_start(self, source_id: int) -> None:
        stats = self._stats.get(source_id)
        if stats is not None:
            stats.failures_since_success = stats.errors_since_success = 0
        self._cooldown.pop(source_id, None)  # a changed add-on: it may work again
        self._attention.pop(source_id, None)
        self._signing_in.pop(source_id, None)
        if self.notices is not None:
            self.notices.addon_answered(source_id)

    async def reorder(
        self,
        ordered_ids: list[int],
        *,
        also: Callable[[aiosqlite.Connection], Awaitable[None]] | None = None,
    ) -> None:
        """Put the add-ons in this order; those it leaves out follow, in their order. The
        steps are numbered in the new order (plays ask by step, ``streaming``, so the two
        agree): add-ons next to each other that shared a step still share one, and every
        other add-on starts a new one."""
        async with self.store.transaction() as conn:
            async with conn.execute("SELECT id, step FROM sources ORDER BY position, id") as cursor:
                old = {int(row["id"]): int(row["step"]) for row in await cursor.fetchall()}
            listed = list(dict.fromkeys(i for i in ordered_ids if i in old))
            order = listed + [i for i in old if i not in set(listed)]
            step = 0
            for position, source_id in enumerate(order, start=1):
                if position == 1 or old[source_id] != old[order[position - 2]]:
                    step += 1
                await conn.execute(
                    "UPDATE sources SET position = ?, step = ? WHERE id = ?",
                    [position, step, source_id],
                )
            if also is not None:
                await also(conn)
        await self.invalidate()

    async def arrange(
        self,
        steps: Sequence[tuple[Sequence[int], float]],
        *,
        also: Callable[[aiosqlite.Connection], Awaitable[None]] | None = None,
    ) -> None:
        """Save the plan: its steps in order, each with its add-ons and its time (each
        add-on's ``step_seconds``). Its add-ons take the places in the list of the add-ons
        it has, in its order; the others (catalog-only add-ons) keep theirs."""
        listed = [source_id for ids, _ in steps for source_id in ids]
        if len(set(listed)) != len(listed):
            raise ValueError("an add-on is in two steps")
        for _, seconds in steps:
            if not 0 < seconds <= 600:
                raise ValueError("a step's time must be between 0 and 600 seconds")
        async with self.store.transaction() as conn:
            async with conn.execute("SELECT id FROM sources ORDER BY position, id") as cursor:
                every = [int(row["id"]) for row in await cursor.fetchall()]
            if set(listed) - set(every):
                raise ValueError("an add-on in the plan is not in the list")
            chosen, placed = set(listed), iter(listed)
            order = [next(placed) if source_id in chosen else source_id for source_id in every]
            step_of = {i: (n, seconds) for n, (ids, seconds) in enumerate(steps, 1) for i in ids}
            last = len(steps)
            for position, source_id in enumerate(order, start=1):
                if source_id in step_of:
                    step, seconds = step_of[source_id]
                    await conn.execute(
                        "UPDATE sources SET position = ?, step = ?, step_seconds = ? WHERE id = ?",
                        [position, step, seconds, source_id],
                    )
                else:  # (a step of its own, after the plan's, should it supply audio)
                    last += 1
                    await conn.execute(
                        "UPDATE sources SET position = ?, step = ? WHERE id = ?",
                        [position, last, source_id],
                    )
            if also is not None:
                await also(conn)
        await self.invalidate()

    async def remove(
        self,
        source_id: int,
        *,
        also: Callable[[aiosqlite.Connection], Awaitable[None]] | None = None,
    ) -> None:
        async with self.store.transaction() as conn:
            await conn.execute("DELETE FROM sources WHERE id = ?", [source_id])
            if also is not None:
                await also(conn)
        self._cooldown.pop(source_id, None)
        self._attention.pop(source_id, None)
        self._signing_in.pop(source_id, None)
        self._stats.pop(source_id, None)
        if self.notices is not None:
            self.notices.addon_answered(source_id)
        await self.invalidate()

    async def lists(self, address: str) -> bool:
        """Whether an add-on in the list, on or off, is at ``address``'s origin."""
        wanted = origin(address)
        rows = await self.store.fetchall("SELECT base_url FROM sources")
        return wanted is not None and any(origin(row["base_url"]) == wanted for row in rows)

    async def sync(
        self,
        addons: Sequence[AddonSettings],
        *,
        renamed: Callable[[aiosqlite.Connection, str, str], Awaitable[None]] | None = None,
    ) -> list[tuple[str, str]]:
        """Make the stored add-ons match the configuration: added, updated and enabled in
        its order. Stored add-ons it does not name are disabled and placed after them. The
        add-on a name is: the one holding its identity (``_holders``); one renamed in the
        dashboard since is found by the key the file's name gave it, and takes that name
        again - ``renamed(conn, old, new)`` writing, in that rename's transaction, what
        must follow it (the settings that named it). Returns those renames."""
        rows = await self.stored()
        existing = _holders(rows)
        keyed = {row.key: row for row in rows}
        named = {addon.name for addon in addons}
        order: list[int] = []
        renames: list[tuple[str, str]] = []
        steps = _file_steps(addons)
        for addon in addons:
            reach = Reach(addon.reach)
            base_url = addon.base_url.get_secret_value()
            # The add-on holding the key the file's name made is the one it names - also when
            # it was renamed in the dashboard since (unless the file names it by its new name
            # too); else the one holding that name (``_holders``).
            found = keyed.get(addon_key(addon.name))
            source_id: int | None = None
            if (
                found is not None
                and found.id not in order
                and (found.name == addon.name or found.name not in named)
            ):
                source_id = found.id
                if found.name != addon.name:
                    also = (
                        None if renamed is None else partial(_also, renamed, found.name, addon.name)
                    )
                    # (A duplicate left with the name - storage names were not unique - is
                    # not the add-on: it is disabled below.)
                    await self.update(source_id, name=addon.name, unique_name=False, also=also)
                    renames.append((found.name, addon.name))
            elif (holder := existing.get(addon.name)) is not None and holder not in order:
                source_id = holder
            if source_id is None:
                source_id = await self.add(
                    addon.name,
                    base_url,
                    addon.settings,
                    reach=reach,
                    budget_seconds=addon.budget_seconds,
                    limits=_configured(addon),
                    downloads=addon.downloads,
                    preparations=addon.preparations,
                    capacity_group=addon.capacity_group,
                    step=steps[len(order)],
                    step_seconds=addon.step_seconds,
                    slow_after=addon.slow_after,
                )
            else:
                await self.update(
                    source_id,
                    base_url=base_url,
                    settings=addon.settings,
                    reach=reach,
                    budget_seconds=addon.budget_seconds,
                    clear_budget=addon.budget_seconds is None,
                    limits=_configured(addon),
                    downloads=addon.downloads,
                    preparations=addon.preparations,
                    capacity_group=addon.capacity_group,
                    clear_downloads=addon.downloads is None,
                    clear_preparations=addon.preparations is None,
                    step=steps[len(order)],
                    step_seconds=addon.step_seconds,
                    clear_step_seconds=addon.step_seconds is None,
                    slow_after=addon.slow_after,
                    clear_slow_after=addon.slow_after is None,
                )
                await self.set_enabled(source_id, True)
            order.append(source_id)
        others = [row.id for row in rows if row.id not in order]
        for offset, source_id in enumerate(others, start=1):  # (off, after the list)
            await self.update(source_id, step=len(addons) + offset)
        if others:
            await self.set_enabled_many(dict.fromkeys(others, False))
        await self.reorder(order + others)
        await self.stored()  # (the keys by name, as the list is now)
        return renames

    async def differs(self, addons: Sequence[AddonSettings]) -> list[str]:
        """What ``sync`` would change: "the list" (other add-ons on, or another order) and
        the names of the add-ons whose address, network, settings, times or limits differ
        (never their values). Empty: the stored list is the configuration's."""
        stored = await self.stored()
        found: list[str] = []
        if [s.name for s in stored if s.enabled] != [a.name for a in addons]:
            found.append("the list")
        holders = _holders(stored)
        first = {source.name: source for source in stored if holders[source.name] == source.id}
        # The file's steps: add-ons that start together (``with_previous``) share one.
        listed = [first.get(addon.name) for addon in addons]
        steps = _file_steps(addons)
        for index in range(1, len(listed)):
            kept, before = listed[index], listed[index - 1]
            if kept is None or before is None:
                continue
            if (kept.step == before.step) != (steps[index] == steps[index - 1]):
                found.append("the steps")
                break
        for addon in addons:
            kept = first.get(addon.name)
            if kept is not None and (
                kept.base_url != addon.base_url.get_secret_value()
                or kept.reach != Reach(addon.reach)
                or kept.settings != addon.settings
                or kept.budget != addon.budget_seconds
                or kept.step_seconds != addon.step_seconds
                or kept.slow_after != addon.slow_after
                or kept.limits != _configured(addon)
                or kept.downloads != addon.downloads
                or kept.preparations != addon.preparations
                or kept.capacity_group != addon.capacity_group.strip()
            ):
                found.append(addon.name)
        return found

    async def invalidate(self) -> None:
        """Reload the configuration on next use. Clients in use by pinned plays are kept
        open (retired) instead of being closed under them."""
        if self._sources:
            deadline = self.clock() + self.retire_after
            self._retired += [(deadline, source.http) for source in self._sources.values()]
        self._sources = None
        await self._close_retired()

    async def _close_retired(self, everything: bool = False) -> None:
        now = self.clock()
        keep = []
        for deadline, client in self._retired:
            if everything or deadline <= now:
                await client.aclose()
            else:
                keep.append((deadline, client))
        self._retired = keep

    async def enabled(self) -> list[Source]:
        """Enabled sources in the user's order (connections are reused between calls)."""
        async with self._rebuild:
            if self._sources is None:
                every = await self.store.fetchall(
                    "SELECT id, name, key, base_url, settings, position, reach, budget_seconds,"
                    " requests_per_second, request_burst, audio_openings, downloads,"
                    " preparations, capacity_group, step, step_seconds, slow_after"
                    " FROM sources WHERE enabled = 1 ORDER BY position, id"
                )
                rows = every
                await refresh_tls()  # (the trust store, if it changed)
                # Each add-on's limits: its own over the installation's.
                self._limited = [(row["base_url"], _limits(row)) for row in rows]
                self.paces.apply(self._limited)
                sources = {}
                for row in rows:
                    reach = Reach(row["reach"])
                    budget = row["budget_seconds"]
                    # A slow add-on's requests may take as long as its own budget.
                    timeout = max(self.request_timeout, budget or 0)
                    http = policy_client(
                        reach, timeout=httpx.Timeout(timeout), resolver=self.resolver
                    )
                    # (Its address's limits until its manifest names the add-on - unless
                    # it was named before.)
                    pace = self.paces.of(
                        row["base_url"], self.paces.identity(row["base_url"]) or ""
                    )
                    addon = Addon(
                        row["base_url"], json.loads(row["settings"]), http, pace, self.paces
                    )
                    stats = self._stats.setdefault(row["id"], SourceStats())
                    sources[row["id"]] = Source(
                        row["id"], row["name"], row["position"], reach, addon, http, stats,
                        budget, row["downloads"], row["preparations"], row["capacity_group"],
                        row["key"], row["step"], row["step_seconds"], row["slow_after"],
                    )  # fmt: skip
                self._sources = self._listed = sources
            return sorted(self._sources.values(), key=lambda s: (s.position, s.id))

    async def streaming(self) -> list[Source]:
        """The enabled sources that may deliver audio (``Source.streams``), in the plan's
        order: those a play, a download or a preparation asks - not an add-on whose
        manifest declares no ``stream`` (its catalog is used all the same). By step, then
        by place in the list: an add-on outside the plan (a catalog-only one, while its
        manifest is not known) keeps its place in the list but is asked in its own step,
        after the plan's - never between the add-ons of a step, nor before the plan."""
        found = [source for source in await self.enabled() if source.streams]
        return sorted(found, key=lambda s: (s.step, s.position, s.id))

    def allows_downloads(self, source_id: int) -> bool:
        """Whether the add-on's manifest, as read already, does not ask not to be used for
        downloads; one whose manifest is not known yet: no."""
        source = self._listed.get(source_id)
        manifest = None if source is None else source.addon.known
        return manifest is not None and manifest.downloads

    def cooling(self, source_id: int) -> bool:
        """Whether the routing passes the source over now: it cools down (errors in a row,
        timeouts), or it is left alone after a rate limit."""
        return self._cooling_for(source_id) > 0

    def _cooling_for(self, source_id: int) -> float:
        until = max(self._cooldown.get(source_id, 0.0), self._signing_in.get(source_id, 0.0))
        left = max(0.0, until - self.clock())
        source = self._listed.get(source_id)
        pace = None if source is None else source.pace
        return left if pace is None else max(left, pace.blocked)

    def cooling_until(self, source_id: int) -> float | None:
        """When a source's cooldown ends (wall clock), or None when it is not cooling down."""
        left = self._cooling_for(source_id)
        return time.time() + left if left > 0 else None

    def stats(self, source_id: int) -> SourceStats | None:
        """A source's counters since startup, and its recent attempts - also those saved
        before it (None: neither)."""
        return self._stats.get(source_id)

    async def stored(self, conn: aiosqlite.Connection | None = None) -> list[StoredSource]:
        """Every stored add-on, disabled ones too, in the user's order (``conn``: read in
        the caller's transaction)."""
        sql = (
            "SELECT id, name, key, base_url, settings, enabled, position, reach, budget_seconds,"
            " requests_per_second, request_burst, audio_openings, downloads,"
            " preparations, capacity_group, step, step_seconds, slow_after"
            " FROM sources ORDER BY position, id"
        )
        if conn is None:
            rows = await self.store.fetchall(sql)
        else:
            async with conn.execute(sql) as cursor:
                rows = list(await cursor.fetchall())
        found = []
        for row in rows:
            try:
                settings = json.loads(row["settings"])
            except ValueError:
                settings = {}
            found.append(
                StoredSource(
                    int(row["id"]),
                    row["name"],
                    row["base_url"],
                    settings if isinstance(settings, dict) else {},
                    bool(row["enabled"]),
                    int(row["position"]),
                    Reach(row["reach"]),
                    row["budget_seconds"],
                    _limits(row),
                    row["downloads"],
                    row["preparations"],
                    row["capacity_group"],
                    self.paces.identity(row["base_url"]) if row["enabled"] else None,
                    row["key"],
                    int(row["step"]),
                    row["step_seconds"],
                    row["slow_after"],
                )
            )
        holders = _holders(found)
        self._keys = {
            source.name: source.key for source in found if holders[source.name] == source.id
        }
        self._held = {source.key for source in found}
        return found

    def key_of(self, name: str) -> str | None:
        """The key of the add-on named ``name`` as the list was last read (``stored``), for a
        catalog built before its first request; None: no add-on has that name."""
        return self._keys.get(name)

    def vacant_key(self, name: str) -> str:
        """The key an add-on added under ``name`` now would get: one no add-on holds (as
        the list was last read), so never another add-on's - for a catalog named for an
        add-on that is not in the list (unavailable until one is added under that name)."""
        attempt = 1
        while (key := addon_key(name, attempt)) in self._held:
            attempt += 1
        return key

    async def pace_at(self, url: str, base_url: str | None = None) -> AddonPace | None:
        """The limits a request to ``url`` - a manifest request of the add-on configured at
        ``base_url`` (the dashboard's checks), or a hop of its redirect - counts at: at the
        add-on's origin, those of that enabled add-on once its manifest named it; else the
        address's - with the enabled add-ons' own limits applied (they are read with the
        list: before the first play, after an edit)."""
        await self.enabled()
        base = base_url or url
        if origin(url) is not None and origin(url) == origin(base):
            return self.paces.of(url, self.paces.identity(base) or "")
        return self.paces.of(url)

    def cool(self, seconds: float) -> None:
        """How long an add-on is left alone after a rate limit that names no time (the
        setting ``cooldown_seconds``, changed)."""
        self.paces.cooldown = seconds
        for pace in self.paces._paces.values():
            pace.cooldown = seconds

    def limit(self, limits: Limits) -> None:
        """The installation's limits on what one add-on is sent (the settings, changed):
        from now on, for every add-on without its own."""
        self.paces.defaults = limits
        self.paces.apply(self._limited)

    def cool_down(self, source_id: int, seconds: float) -> None:
        """The routing passes the source over for ``seconds`` - or until its cooldown under
        way ends, when that is later: a new cooldown never shortens one."""
        until = self.clock() + seconds
        self._cooldown[source_id] = max(until, self._cooldown.get(source_id, until))

    def limited(self, source: Source, seconds: float, *, audio: bool = False) -> float:
        """The source answered "too many requests": no API request is sent to the add-on -
        by any entry configured for it (other add-ons at its address are asked) - for
        ``seconds`` (``AddonPace.block``: at least a
        moment, an hour at most, never shorter than a block under way); ``audio``: its
        audio said so - no audio request either. Returns the seconds it is left alone for
        now. (A source without limits - tests: its cooldown.)"""
        if source.pace is None:
            self.cool_down(source.id, seconds)
            return self._cooling_for(source.id)
        return source.pace.block(seconds, audio=audio)

    def needs(self, source_id: int, kind: str, url: str | None, seconds: float) -> bool:
        """The add-on said it needs its operator (``kind``: "sign_in"): it is passed over
        for ``seconds`` (asked again after them; 0: not passed over), and shown so until it
        delivers again or is changed (``answered``). True when it is new (or another need,
        another page)."""
        found = self._attention.get(source_id)
        new = found is None or (found.kind, found.url) != (kind, url)
        if new:
            self._attention[source_id] = Attention(kind, url, time.time())
            if kind == "sign_in" and self.notices is not None:
                source = self._listed.get(source_id) or (self._sources or {}).get(source_id)
                name = source.name if source is not None else f"#{source_id}"
                self.notices.addon_needs_sign_in(source_id, name, url)
        if seconds > 0:  # (none: shown, not passed over - a catalog's add-on)
            self._signing_in[source_id] = self.clock() + seconds
        return new

    def passed_over_for_sign_in(self, source_id: int) -> bool:
        """Whether a play passes the add-on over now because its operator must sign in."""
        return self._signing_in.get(source_id, 0.0) > self.clock()

    def attention(self, source_id: int) -> Attention | None:
        """What the add-on said it needs from its operator, until it no longer does
        (``answered``)."""
        return self._attention.get(source_id)

    def answered(self, source_id: int) -> None:
        """The add-on no longer needs its operator (it delivered audio, or was changed or
        turned off and on): not shown so, nor passed over for it, any more - a cooldown of
        its own stays. (A need noted before a restart, and kept for its notification, ends
        here too.)"""
        if self.notices is not None:
            self.notices.addon_answered(source_id)
        if self._attention.pop(source_id, None) is None:
            return
        self._signing_in.pop(source_id, None)

    def succeeded(self, source: Source, latency: float) -> None:
        self.answered(source.id)
        source.stats.successes += 1
        source.stats.last_latency = latency
        source.stats.last_success_at = time.time()
        source.stats.failures_since_success = source.stats.errors_since_success = 0
        source.stats.timeouts_since_delivery = 0  # a delivery ends its run of timeouts

    def failed(self, source: Source, reason: str) -> None:
        source.stats.failures += 1
        source.stats.last_failure = reason
        source.stats.last_failure_at = time.time()
        source.stats.failures_since_success += 1

    def attempted(self, source: Source, attempt: Attempt) -> None:
        """One attempt at ``source`` at byte zero: kept with its recent ones, and in the
        database with the next write."""
        source.stats.recent.append(attempt)
        row = (source.id, time.time(), attempt.answer, int(attempt.delivered), attempt.seconds)
        self._unsaved.append(row)
        del self._unsaved[:-MAX_UNSAVED]

    async def load_attempts(self, clock: Callable[[], float]) -> None:
        """The recent attempts saved before a restart, each source's last
        ``RECENT_ATTEMPTS`` within ``MEASURED_SECONDS``, on ``clock`` (the deliverer's).
        Attempts recorded since the start (none, when called at startup) come after them."""
        wall, now = time.time(), clock()
        rows = await self.store.fetchall(
            "SELECT source_id, at, answer, delivered, seconds FROM source_attempts"
            " WHERE at >= ? ORDER BY source_id, id",
            [wall - MEASURED_SECONDS],
        )
        loaded: dict[int, list[Attempt]] = {}
        for row in rows:
            # A wall clock that was ahead then: not newer than now.
            age = max(0.0, wall - float(row["at"]))
            attempt = Attempt(now - age, str(row["answer"]), bool(row["delivered"]),
                              float(row["seconds"]))  # fmt: skip
            loaded.setdefault(int(row["source_id"]), []).append(attempt)
        for source_id, attempts in loaded.items():
            stats = self._stats.setdefault(source_id, SourceStats())
            recorded = list(stats.recent)
            stats.recent.clear()
            stats.recent.extend(attempts + recorded)

    async def save_attempts(self) -> None:
        """Write the attempts recorded since the last write; keep each source's last
        ``RECENT_ATTEMPTS`` (in the order they were written) within ``MEASURED_SECONDS`` in
        the database. Those of a source removed meanwhile are dropped. Not cut short by
        a cancellation (the stop's own write would repeat a committed one)."""
        rows, self._unsaved = self._unsaved, []
        try:
            with anyio.CancelScope(shield=True):
                async with self.store.transaction() as conn:
                    await conn.executemany(
                        "INSERT INTO source_attempts (source_id, at, answer, delivered, seconds)"
                        " SELECT ?, ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM sources WHERE id = ?)",
                        [(*row, row[0]) for row in rows],
                    )
                    for source_id in sorted({row[0] for row in rows}):
                        await conn.execute(
                            "DELETE FROM source_attempts WHERE source_id = ? AND id NOT IN"
                            " (SELECT id FROM source_attempts WHERE source_id = ?"
                            " ORDER BY id DESC LIMIT ?)",
                            [source_id, source_id, RECENT_ATTEMPTS],
                        )
                    await conn.execute(
                        "DELETE FROM source_attempts WHERE at < ?",
                        [time.time() - MEASURED_SECONDS],
                    )
        except BaseException:
            self._unsaved = (rows + self._unsaved)[-MAX_UNSAVED:]  # the next write, then
            raise

    async def keep_attempts(self, interval: float = SAVE_SECONDS) -> None:
        """Write the recent attempts now and then (the app's background task)."""
        while True:
            await anyio.sleep(interval)
            try:
                await self.save_attempts()
            except Exception as exc:  # the next round tries again
                log.warning("add-on measurements not saved: %s", type(exc).__name__)

    async def aclose(self) -> None:
        try:
            await self.save_attempts()
        except Exception as exc:
            log.warning("add-on measurements not saved: %s", type(exc).__name__)
        await self.invalidate()
        await self._close_retired(everything=True)


def _holders(sources: Iterable[StoredSource]) -> dict[str, int]:
    """Each name's add-on (names were not unique in storage): of several with one name,
    the one holding the key that name made (migration 0032 gave it to the first enabled),
    else the first enabled, else the first, in the list's order - as the migration chose,
    so startup and a catalog's references agree on the add-on that owns them."""
    found: dict[str, int] = {}
    ranked = sorted(
        sources, key=lambda s: (s.key != addon_key(s.name), not s.enabled, s.position, s.id)
    )
    for source in ranked:
        found.setdefault(source.name, source.id)
    return found


async def _also(
    renamed: Callable[[aiosqlite.Connection, str, str], Awaitable[None]],
    old: str,
    new: str,
    conn: aiosqlite.Connection,
) -> None:
    await renamed(conn, old, new)


async def _free_key(conn: aiosqlite.Connection, name: str) -> str:
    """The key for an add-on added under ``name`` now: the one the name makes, unless
    another add-on has it (one added under this name and renamed since)."""
    attempt = 1
    while True:
        key = addon_key(name, attempt)
        cursor = await conn.execute("SELECT 1 FROM sources WHERE key = ?", [key])
        if await cursor.fetchone() is None:
            return key
        attempt += 1


def _limits(row: Any) -> Limits:
    return Limits(row["requests_per_second"], row["request_burst"], row["audio_openings"])


def _capacity(downloads: int | None, preparations: int | None, group: str) -> None:
    for name, value in (("downloads", downloads), ("preparations", preparations)):
        if value is not None and (type(value) is not int or not 0 <= value <= MAX_LIMIT):
            raise ValueError(f"{name} must be an integer between 0 and {MAX_LIMIT}")
    if not isinstance(group, str) or len(group) > 100:
        raise ValueError("capacity_group must be text of at most 100 characters")


def _configured(addon: AddonSettings) -> Limits:
    return Limits(addon.requests_per_second, addon.request_burst, addon.audio_openings)


def _checked(limits: Limits) -> Limits:
    """An add-on's own limits as they are stored (ValueError: out of range)."""
    rate, burst, openings = limits.requests_per_second, limits.request_burst, limits.audio_openings
    if rate is not None and not 0 <= rate <= MAX_LIMIT:
        raise ValueError(f"requests_per_second must be between 0 and {MAX_LIMIT}")
    if burst is not None and not 1 <= burst <= MAX_LIMIT:
        raise ValueError(f"request_burst must be between 1 and {MAX_LIMIT}")
    if openings is not None and not 0 <= openings <= MAX_LIMIT:
        raise ValueError(f"audio_openings must be between 0 and {MAX_LIMIT}")
    return Limits(
        None if rate is None else float(rate),
        None if burst is None else int(burst),
        None if openings is None else int(openings),
    )


def _file_steps(addons: Sequence[AddonSettings]) -> list[int]:
    """The steps of the file's list: a new one for each add-on, the one before's for an add-on
    that starts together with it (``with_previous``)."""
    steps: list[int] = []
    for addon in addons:
        if steps and addon.with_previous:
            steps.append(steps[-1])
        else:
            steps.append(steps[-1] + 1 if steps else 1)
    return steps


def _times(budget: float | None, step: float | None, slow_after: float | None) -> None:
    """An add-on's own times, as the configuration allows them."""
    if budget is not None and not 0 < budget <= 600:
        raise ValueError("budget_seconds must be between 0 and 600")
    if step is not None and not 0 < step <= 600:
        raise ValueError("step_seconds must be between 0 and 600")
    if slow_after is not None and not 1 <= slow_after <= 10:
        raise ValueError("slow_after must be between 1 and 10")

"""The album grouping of the library Shijhon adds music to, and when it pauses additions.

Navidrome 0.65 makes an album's ID by a rule (``matching/grouping.py`` ``AlbumRule``): the
library's own "Album grouping" (``pidAlbum`` of ``/api/library/{id}``), else the global
``PID.Album`` (``/api/config``, shown to administrators while Navidrome's
``DevUIShowConfig`` is on, the default). A library scanned
before 0.65 keeps 0.64's rule as its own; a new library gets the new default. Shijhon's
album matching, fills and imports follow the rule in effect.

- **The rule is recorded** the first time Shijhon sees the library (``album_grouping``).
  When the rule in effect differs from the recorded one later, Navidrome regroups the
  library at its next scan and gives albums new IDs, which Shijhon's records of owned
  albums no longer match: nothing is added to the library (placeholders written, releases
  added back, imported files published) until the rule is set back or an administrator
  accepts the new one on the dashboard (``accept``), and the dashboard says why. Nothing
  is remapped.
- **A rule Shijhon cannot read** - the library has none of its own and Navidrome does not
  show its configuration - is not guessed: nothing is added until it can be read (the
  library given its own grouping, or ``DevUIShowConfig`` on), and the dashboard says so.
- **A rule Shijhon cannot follow for fills** - one with ``folder`` (placeholders live in
  their own folder, so they never join an owned album), Navidrome's ``album_legacy``, or a
  tag placeholders do not carry - stops completing albums the person owns part of; catalog
  albums are still added as albums of their own.

Like the PurgeMissing gate (``checks.py``), each addition asks Navidrome again (the rule
changes in Navidrome's settings without a restart); displays use a value kept a while.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

from shijhon.matching.grouping import DEFAULT_RULE, AlbumRule
from shijhon.navidrome.client import NavidromeError, NavidromeService
from shijhon.store import Store

log = logging.getLogger(__name__)

UNREACHABLE_SECONDS = 5.0  # how long "Navidrome does not answer" is believed
# What a rule may name for fills to follow it: placeholders copy an owned file's album tags
# (``placeholders/tags.py`` ``ALBUM_TAGS``) and Navidrome derives these two from them.
DERIVED = frozenset({"album", "albumartistid"})


@dataclass(frozen=True)
class GroupingDecision:
    """The last look at the library's album rule. ``state``: "following"; "by folder" and
    "not followable" (catalog albums are added, owned albums are not completed);
    "changed" and "not shown" (nothing is added); "unreachable"; "unchecked". ``rule``: the rule in
    effect (None: not known); ``recorded``: the one Shijhon recorded. ``adding``: why
    nothing is added to the library (None: it may be); ``completing``: why owned albums
    are not completed (None: they may be)."""

    state: str
    rule: AlbumRule | None = None
    recorded: str = ""
    adding: str | None = None
    completing: str | None = None


def unfollowed(rule: AlbumRule) -> str:
    """Why fills cannot follow ``rule`` ("": they can)."""
    from shijhon.placeholders.tags import ALBUM_TAGS

    if rule.legacy:
        return "it is Navidrome's legacy album grouping"
    if rule.by_folder:
        return "it groups albums by folder, and catalog songs are kept in their own folder"
    other = sorted(rule.attributes() - DERIVED - set(ALBUM_TAGS) - {""})
    if other or "" in rule.attributes():
        named = ", ".join(other) or "an empty name"
        return f"it uses {named}, which catalog songs do not carry"
    return ""


class AlbumGrouping:
    """The rule in effect for ``navidrome.library_id``, as recorded and as found."""

    def __init__(
        self,
        navidrome: NavidromeService,
        store: Store,
        *,
        recheck_seconds: float = 600.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.navidrome = navidrome
        self.store = store
        self.recheck = recheck_seconds
        self.clock = clock
        self._until = 0.0
        self._said: str | None = ""  # the last refusal logged
        self.decision = GroupingDecision(
            "unchecked", adding="not checked yet", completing="not checked yet"
        )

    @property
    def library_id(self) -> int:
        return self.navidrome.library_id

    async def decide(self, *, fresh: bool = False) -> GroupingDecision:
        """The decision; ``fresh``: asked of Navidrome now (before each addition),
        otherwise one is kept a while (displays, matching)."""
        if not fresh and self.clock() < self._until:
            return self.decision
        spec = await self._spec()
        if spec == "":
            why = (
                "the library has no album grouping of its own and Navidrome does not show"
                " its configuration (DevUIShowConfig is off), so the grouping its albums"
                " follow is not known: nothing is added to the library until it can be read"
            )
            self.decision = GroupingDecision(
                "not shown", None, await self.recorded() or "", adding=why, completing=why
            )
            self._until = self.clock() + self.recheck
            self._log(self.decision)
            return self.decision
        if spec is None:
            self.decision = GroupingDecision(
                "unreachable",
                self.decision.rule,
                self.decision.recorded,
                adding="Navidrome does not answer: nothing is added to the library now",
                completing="Navidrome does not answer",
            )
            self._until = self.clock() + UNREACHABLE_SECONDS
            return self.decision
        rule = AlbumRule.parse(spec)
        recorded = await self.recorded()
        if recorded is None:
            await self.store.execute(
                "INSERT OR IGNORE INTO album_grouping (library_id, spec, recorded_at)"
                " VALUES (?,?,?)",
                [self.library_id, rule.spec, time.time()],
            )
            recorded = await self.recorded() or rule.spec
            if recorded == rule.spec:
                log.info("library %d groups albums by %s (recorded)", self.library_id, rule.spec)
        self.decision = self._decision(rule, recorded)
        self._until = self.clock() + self.recheck
        self._log(self.decision)
        return self.decision

    def _decision(self, rule: AlbumRule, recorded: str) -> GroupingDecision:
        if rule.spec != recorded:
            why = (
                f'the library\'s album grouping changed from "{recorded}" to "{rule.spec}"'
                " since Shijhon recorded it: Navidrome gives regrouped albums new IDs, so"
                " nothing is added to the library until the grouping is set back or the new"
                " one is accepted on the dashboard"
            )
            return GroupingDecision("changed", rule, recorded, adding=why, completing=why)
        if reason := unfollowed(rule):
            why = f'the library\'s album grouping "{rule.spec}" cannot be followed ({reason})'
            state = "by folder" if rule.by_folder else "not followable"
            return GroupingDecision(state, rule, recorded, completing=why)
        return GroupingDecision("following", rule, recorded)

    def _log(self, decision: GroupingDecision) -> None:
        said = decision.adding or decision.completing
        if said == self._said:
            return
        if decision.adding:
            log.error("%s", decision.adding)
        elif decision.completing:
            log.warning("%s: owned albums are not completed", decision.completing)
        elif self._said:
            log.info("library %d: its album grouping is followed again", self.library_id)
        self._said = said

    async def adding_refused(self) -> str | None:
        """Why nothing may be added to the library now (asked of Navidrome now)."""
        return (await self.decide(fresh=True)).adding

    async def completing_refused(self, *, fresh: bool = True) -> str | None:
        """Why owned albums may not be completed now (also when nothing may be added)."""
        return (await self.decide(fresh=fresh)).completing

    async def rule(self) -> AlbumRule:
        """The rule albums are told apart by: the one in effect, else the recorded one,
        else Navidrome's default (a value kept a while)."""
        decision = await self.decide()
        if decision.rule is not None:
            return decision.rule
        return AlbumRule.parse(decision.recorded or DEFAULT_RULE)

    async def recorded(self) -> str | None:
        row = await self.store.fetchone(
            "SELECT spec FROM album_grouping WHERE library_id=?", [self.library_id]
        )
        return str(row["spec"]) if row is not None else None

    async def accept(self, by: str, shown: str) -> GroupingDecision:
        """Record the rule in effect as the library's (an administrator's word on the
        dashboard, once Navidrome regrouped the library): additions go on. ``shown``: the
        rule the administrator saw and kept. Refused (``ValueError``) while the rule cannot
        be read, or when it is another than the one shown by now."""
        decision = await self.decide(fresh=True)
        if decision.state == "unreachable" or decision.rule is None:  # (or not shown)
            raise ValueError("the library's album grouping is not known")
        if decision.rule.spec != AlbumRule.parse(shown).spec:
            raise ValueError("the library's album grouping changed again")
        await self.store.execute(
            "INSERT INTO album_grouping (library_id, spec, recorded_at, accepted_by)"
            " VALUES (?,?,?,?) ON CONFLICT (library_id) DO UPDATE SET spec=excluded.spec,"
            " recorded_at=excluded.recorded_at, accepted_by=excluded.accepted_by",
            [self.library_id, decision.rule.spec, time.time(), by],
        )
        log.warning(
            "library %d: album grouping %s accepted by %s (was %s)",
            self.library_id,
            decision.rule.spec,
            by,
            decision.recorded,
        )
        return await self.decide(fresh=True)

    async def _spec(self) -> str | None:
        """The rule in effect as Navidrome has it; None when Navidrome does not answer;
        "" when the library has none of its own and Navidrome does not show its
        configuration (404, or 403): the global rule is not known."""
        try:
            library = await self.navidrome.native_json("GET", f"library/{self.library_id}")
        except NavidromeError:
            return None
        except Exception as exc:  # never an error for the request that asked
            log.debug("album grouping not read: %s", type(exc).__name__)
            return None
        own = library.get("pidAlbum") if isinstance(library, dict) else None
        if isinstance(own, str) and own.strip():
            return own
        try:
            config = await self.navidrome.native_json("GET", "config/")
        except NavidromeError as exc:
            if exc.status not in (403, 404):
                return None
            config = None
        except Exception as exc:
            log.debug("album grouping not read: %s", type(exc).__name__)
            return None
        if config is None:
            return ""
        settings = config.get("config") if isinstance(config, dict) else None
        pid = settings.get("PID") if isinstance(settings, dict) else None
        found = pid.get("Album") if isinstance(pid, dict) else None
        return found if isinstance(found, str) and found.strip() else DEFAULT_RULE

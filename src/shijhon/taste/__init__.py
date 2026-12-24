# ruff: noqa: S608 -- SQL identifiers and placeholders are constants; values are bound.
"""Each person's taste: listening logs, steering and the artist profile.

``Taste`` is the service later phases use: ``logs`` (what apps report, and exposures),
``steering`` (hides, Boost and Turn off, Tune reactions, the rating switch, with Undo),
``profiles`` (the stored artist profile). Everything is per person (Navidrome's user ID),
kept locally and removed with the account (``owners`` and ``forget``, for the hourly
removed-account sweep)."""

from __future__ import annotations

from collections.abc import Callable

from shijhon.store import Store
from shijhon.taste.logs import TasteLogs
from shijhon.taste.profile import TasteProfiles
from shijhon.taste.steering import Steering

# Every table that holds a person's taste, by its owner column.
TABLES = (
    "taste_plays",
    "taste_now_playing",
    "taste_skips",
    "taste_exposures",
    "taste_ratings",
    "taste_steering",
    "taste_snoozes",
    "taste_excluded_songs",
    "taste_exclusions",
    "taste_settings",
    "taste_agent_changes",
    "taste_agent_requests",
    "taste_artists",
    "taste_profiles",
    "new_release_follows",
    "new_release_scores",
    "new_releases",
    "new_release_artists",
    "new_release_accounts",
)


class Taste:
    def __init__(
        self, store: Store, logs: TasteLogs, steering: Steering, profiles: TasteProfiles
    ) -> None:
        self.store = store
        self.logs = logs
        self.steering = steering
        self.profiles = profiles
        self.exclusions = profiles.exclusions
        # Told of an account removed (the new releases' memory of it).
        self.removed: Callable[[str], None] | None = None
        logs.rating_changed = profiles.soon
        steering.changed = profiles.soon
        logs.stopped = steering.stopped
        logs.refresh_hidden = steering.refresh
        steering.learning_changed = logs.learning_changed

    async def owners(self) -> set[str]:
        """Everyone with anything kept here."""
        union = " UNION ".join(f"SELECT DISTINCT owner_id FROM {t}" for t in TABLES)
        return {str(r[0]) for r in await self.store.fetchall(union)}

    async def forget(self, owner: str) -> None:
        """Remove everything kept for an account Navidrome no longer has (its new releases
        too), and what it still has waiting; a profile or a check under way for it writes
        nothing more (``taste_removed``)."""
        self.logs.forget(owner)
        async with self.store.transaction() as db:
            for table in TABLES:
                await db.execute(f"DELETE FROM {table} WHERE owner_id=?", [owner])
            await db.execute(
                "INSERT OR REPLACE INTO taste_removed (owner_id, removed_at) VALUES (?, ?)",
                [owner, self.logs.clock()],
            )
        self.steering.forget(owner)
        if self.removed is not None:
            self.removed(owner)


__all__ = ["TABLES", "Steering", "Taste", "TasteLogs", "TasteProfiles"]

"""One durable playlist worker. Preparation and publication have separate checkpoints."""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from typing import TYPE_CHECKING, Any

import aiosqlite
import anyio
from pydantic import SecretStr

from shijhon.access import Principal
from shijhon.catalog.base import Catalog, CatalogError
from shijhon.catalog.cache import CachedCatalog
from shijhon.catalog.model import CREDIT_FIELDS, CatalogRef, CatalogRelease, release_data
from shijhon.config import PlaylistSettings
from shijhon.locks import Pause, fenced
from shijhon.navidrome.client import NavidromeError, NavidromeService
from shijhon.placeholders.daily_cap import CATEGORY, adding_for
from shijhon.placeholders.engine import MaterializeError
from shijhon.playlists import editions, preview_edits, refresh
from shijhon.playlists.ai import Curator, validate
from shijhon.playlists.client import OwnerClient
from shijhon.playlists.edits import Edits, removed_by_agent
from shijhon.playlists.edits import learn as learn_edits
from shijhon.playlists.edits import remembered as remembered_edits
from shijhon.playlists.facts import Tags
from shijhon.playlists.history import History
from shijhon.playlists.imports import Imports
from shijhon.playlists.model import (
    EDITED,
    NO_SAVED_SIGN_IN,
    AIModels,
    AIPreferences,
    CatalogRateLimited,
    Connection,
    Definition,
    PlaylistError,
    Track,
    fingerprint,
)
from shijhon.playlists.navidrome import is_complete
from shijhon.playlists.prompt import Unresolved
from shijhon.playlists.prompt import generate as generate_prompt
from shijhon.playlists.references import entries
from shijhon.playlists.related import RelatedCache
from shijhon.playlists.repository import AI_FIELDS, Repository
from shijhon.playlists.requests import Busy, Requests, SetupRequired
from shijhon.playlists.resolve import Resolver, listed, native_track, same_recording
from shijhon.store import Store
from shijhon.taste.logs import Exposure, TasteLogs
from shijhon.taste.steering import Settings
from shijhon.taste.tuning import MAX_CATALOG_WAIT
from shijhon.views.commits import CommitError, Commits
from shijhon.views.ids import CatalogId, song_id

log = logging.getLogger(__name__)
# How long an agent's change waits for a publication before it is told to send it again.
BUSY_SECONDS = 10.0
if TYPE_CHECKING:
    from shijhon.agents.oauth import OAuth
    from shijhon.catalog.addon import AddonCatalogs
    from shijhon.new_releases import NewReleases
    from shijhon.playlists.sound import Sound
    from shijhon.taste import Taste

_PREPARATION_ERRORS = {
    "owned_decision": (
        "A selected track belongs to an album that is not completed, so its missing songs "
        "cannot be added. An administrator can look at that album; meanwhile, generate a "
        "different selection."
    ),
    "owned_ambiguous": (
        "A selected release cannot be linked to one owned album with confidence. "
        "Generate again or change the selected release."
    ),
    "owned_incompatible": (
        "A selected release cannot safely complete the owned album. "
        "Choose a different release or generate again."
    ),
    "owned_plan": (
        "A selected track's album is completed from another edition. Generate again, or ask "
        "an administrator to look at that album."
    ),
    "owned_complete": (
        "A selected owned album is complete and will not be expanded. "
        "Choose a different recording or generate again."
    ),
    "owned_retry": (
        "Adding the missing songs of a selected track's album failed a moment ago and is "
        "tried again later. Retry this selection later; if it keeps failing, an "
        "administrator can look at that album."
    ),
    "selection_changed": "A selected release changed after it was saved. Generate again.",
    "daily_limit": (
        "The daily limit of added releases is reached, so a selected release could not "
        "be added to the library. Retry later."
    ),
}


# What the library refuses an explicit track for, leaving the track out (``check_tracks``).
LEFT_OUT = frozenset(
    {
        "owned_decision",
        "owned_ambiguous",
        "owned_incompatible",
        "owned_plan",
        "owned_complete",
        "owned_retry",
        "album_collision",
        "daily_limit",
    }
)
# What leaves a song out of a described playlist or a discovery mix too: the account's
# daily cap on adding (``placeholders/daily_cap.py``). The rest is published.
LIMIT_ONLY = frozenset({"daily_limit"})
# A run the daily cap left nothing of: what a scheduled refresh says, put off.
POSTPONED = (
    "This refresh was put off: the daily limit of added releases is reached. The playlist "
    "and its schedule stay as they are, and the next scheduled refresh tries again."
)


class DailyLimit(PlaylistError):
    """The account's daily cap on adding left nothing to publish, or stopped an import:
    no failure of the playlist - nothing is wrong with it, and it works again later."""


COLLISION = (
    "A selected release conflicts with an album already in the library, so it could not be "
    "added. An administrator can look at that album; meanwhile, generate a different "
    "selection."
)


def without_refused(
    data: dict[str, Any], selected: list[Track], refused: dict[str, str]
) -> list[Track]:
    """The selection without ``refused`` (catalog IDs, with why), in ``data`` and in its
    report: each such track becomes unresolved there with reason ``library_refused``. How
    many the account's daily cap on adding left out is kept with the run (``daily_limit``),
    which is how a selection without a report says it."""
    kept = [s for s in selected if s.id not in refused]
    limited = sum(1 for s in selected if refused.get(s.id) == "daily_limit")
    if limited:
        data["daily_limit"] = limited
    resolved = iter(selected)
    for entry in data.get("curation", {}).get("tracks", []):
        if entry.get("outcome") == "unresolved":
            continue
        song = next(resolved)
        if song.id in refused:
            category = refused[song.id]
            entry.pop("song", None)
            entry |= {
                "outcome": "unresolved",
                "reason": "library_refused",
                "detail": _PREPARATION_ERRORS.get(category, COLLISION),
            }
    data["selected"] = [s.model_dump() for s in kept]
    preview_edits.after_refusals(data, selected, refused)
    return kept


def _with_track(message: str, track: Track) -> str:
    """Only frozen user-visible metadata may identify the affected selection."""

    def visible(value: str) -> str:
        return "".join(ch for ch in value[:160] if ch.isprintable())

    return (
        f'{message} Selected track: "{visible(track.title)}" by '
        f'"{visible(track.artist)}", album "{visible(track.album)}".'
    )


def release_fingerprint(release: CatalogRelease) -> str:
    data = release_data(release)
    data.pop("artwork_template", None)
    for name in CREDIT_FIELDS:  # (they credit the release: no part of what it holds)
        data.pop(name, None)
    for song in data["tracks"]:
        song.pop("artwork_template", None)
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


class Playlists:
    def __init__(
        self,
        store: Store,
        native: NavidromeService,
        catalog: Catalog | None,
        commits: Commits | None,
        settings: PlaylistSettings,
        *,
        addons: AddonCatalogs | None = None,
    ) -> None:
        self.repo = Repository(store)
        # Library writes pause for a backup's moment (``locks.Pause``; set by the app).
        self.fence: Pause | None = None
        self.client = OwnerClient(native)
        self.history = History(store, settings)
        self.related = RelatedCache()
        self.history.client = self.client
        self.tags = Tags(store, self.history)
        self.curator = Curator(settings, authorize=self.ai_connection)
        # The catalogs of the add-ons: imports ask them for what the catalog lacks.
        self.addons = addons
        self.resolver = Resolver(self.client, catalog, addons)
        self.catalog, self.commits, self.settings = catalog, commits, settings
        self.requests = Requests(self)
        self.imports = Imports(self)
        self.oauth: OAuth | None = None
        self.library_context: Callable[[str, int], Awaitable[list[dict[str, str]]]] | None = None
        self.sound: Sound | None = None  # sound analysis (AudioMuse-AI), when configured
        self.published: (
            Callable[[Principal, list[Track], list[str], aiosqlite.Connection], Awaitable[None]]
            | None
        ) = None
        # The exposure log (``taste/logs.py``): each published song, in the publication's
        # transaction.
        self.exposures: TasteLogs | None = None
        self.taste: Taste | None = None
        self.new_releases: NewReleases | None = None
        self.changes = anyio.Lock()
        self.worker = anyio.Lock()
        self.wake = anyio.Event()
        self.working = False  # the worker is running: a queued run will be taken up

    @asynccontextmanager
    async def changing(self, seconds: float | None = None) -> AsyncIterator[None]:
        """Hold the changes for a caller with a deadline. A publication can hold them for
        minutes; waiting longer than ``seconds`` raises :class:`Busy` before anything
        changed, instead of the caller's deadline striking at an unknown point."""
        with anyio.move_on_after(BUSY_SECONDS if seconds is None else seconds) as waited:
            await self.changes.acquire()
        if waited.cancelled_caught:
            raise Busy
        try:
            yield
        finally:
            self.changes.release()

    async def aclose(self) -> None:
        await self.history.aclose()
        await self.client.aclose()

    async def connection(
        self,
        owner_id: str,
        *,
        guard: Callable[[aiosqlite.Connection], Awaitable[object]] | None = None,
    ) -> Connection:
        """The account's saved sign-in, checked with Navidrome. ``guard`` (a dashboard
        request's session still signed in) runs in a transaction once the saved sign-in is
        read and before it is used: a sign-in saved meanwhile ended any session it must."""
        connection = await self.repo.connection(owner_id)
        if guard is not None:
            async with self.repo.store.transaction() as db:
                await guard(db)
        if connection is None:
            raise PlaylistError(NO_SAVED_SIGN_IN)
        await self.client.validate(connection)
        if not connection.same_settings(await self.repo.connection(owner_id)):
            raise PlaylistError("The saved playlist authorization changed.")
        return connection

    async def save_connection(
        self,
        connection: Connection,
        *,
        configure_host: bool = False,
        allowed_models: list[str] | None = None,
        also: Callable[[aiosqlite.Connection], Awaitable[object]] | None = None,
    ) -> None:
        """Save personal data; host AI changes always require a current administrator.

        A demoted owner keeps prior data but cannot execute or edit a private host
        connection. Personal model choices never update host configuration.
        Callers serialize this with ``changes``, as with other connection updates.
        ``also`` joins the save's transaction (``Repository.connect``).
        """
        await self.client.validate(connection)
        principal = await self.client.principal(connection)
        old = await self.repo.connection(connection.user_id)
        if not principal.is_admin:
            disabled_ai = (
                connection.backend == "none"
                and not connection.endpoint
                and not connection.model
                and not connection.api_key.get_secret_value()
            )
            changed_host = (
                not connection.use_shared_ai
                and not disabled_ai
                and (
                    old is None or any(getattr(old, k) != getattr(connection, k) for k in AI_FIELDS)
                )
            )
            if configure_host or changed_host or allowed_models is not None:
                raise PlaylistError("Only administrators can configure the host AI service.")
        if allowed_models is not None:
            allowed_models = AIModels(allowed_models=allowed_models).allowed_models
            for model in allowed_models:
                Connection.model_validate({**connection.model_dump(), "model": model})
        if configure_host and connection.use_shared_ai:
            raise PlaylistError("Configure a host connection before sharing it.")
        await self.repo.connect(connection, also=also)
        if self.taste is not None and old is None:
            self.taste.profiles.soon(connection.user_id)
        if configure_host:
            await self.repo.save_shared_ai(connection, allowed_models=allowed_models)

    async def ai_choices(self, owner: str) -> dict[str, Any]:
        """Only approved model names are public; never return the host config."""
        config = await self.repo.shared_ai()
        preferences = await self.repo.ai_preferences(owner)
        models = AIModels(allowed_models=config.get("allowed_models", [])).allowed_models
        default = str(config.get("model", ""))
        return {
            "available": bool(config and config.get("backend") != "none"),
            "default_model": default,
            "allowed_models": list(dict.fromkeys([*([default] if default else []), *models])),
            "model": preferences.model,
        }

    async def describing(self, connection: Connection | None, *, is_admin: bool) -> str:
        """Whether this account can have playlists described now, from saved settings
        alone (for the pages: no request to Navidrome or a model): "ready", "off" (server
        AI is usable but the account chose no AI) or "missing" (no usable AI for it).
        ``_ai_connection`` still checks everything before each request."""
        config = await self.repo.shared_ai()
        server = self.curator.usable(
            str(config.get("backend", "none")),
            str(config.get("endpoint", "")),
            str(config.get("model", "")),
        )
        if connection is None or connection.use_shared_ai:
            return "ready" if server else "missing"
        if connection.backend != "none":  # an older private connection
            return (
                "ready"
                if is_admin
                and self.curator.usable(connection.backend, connection.endpoint, connection.model)
                else ("off" if server else "missing")
            )
        return "off" if server else "missing"

    async def configure_shared_ai(
        self, connection: Connection, *, allowed_models: list[str]
    ) -> None:
        await self.client.validate(connection)
        if not (await self.client.principal(connection)).is_admin:
            raise PlaylistError("Only administrators can configure the host AI service.")
        models = AIModels(allowed_models=allowed_models).allowed_models
        for model in models:
            Connection.model_validate({**connection.model_dump(), "model": model})
        await self.repo.save_shared_ai(connection, allowed_models=models)

    async def choose_ai_model(
        self,
        owner: str,
        model: str,
        *,
        use_shared_ai: bool | None = None,
        guard: Callable[[aiosqlite.Connection], Awaitable[object]] | None = None,
    ) -> None:
        connection = await self.connection(owner, guard=guard)
        preferences = AIPreferences(model=model)
        change_service = use_shared_ai is not None and (
            connection.use_shared_ai != use_shared_ai
            or (not use_shared_ai and connection.backend != "none")
        )
        if change_service:
            connection = connection.model_copy(
                update={
                    "use_shared_ai": use_shared_ai,
                    "backend": "none",
                    "endpoint": "",
                    "model": "",
                    "api_key": SecretStr(""),
                }
            )
        if use_shared_ai is False:
            if change_service:
                await self.save_connection(connection)
            await self.repo.save_ai_preferences(owner, AIPreferences())
            return
        choices = await self.ai_choices(owner)
        if not connection.use_shared_ai or not choices["available"]:
            raise SetupRequired("server_ai", "Select server AI before choosing a personal model.")
        if model and model not in choices["allowed_models"]:
            raise PlaylistError("Choose a model approved by the administrator or use the default.")
        if change_service:
            await self.save_connection(connection)
        else:
            self.curator.require_connection(connection)
        await self.repo.save_ai_preferences(owner, preferences)

    async def ai_connection(self, connection: Connection, *, wait: bool = True) -> Connection:
        """Recheck credentials, role, service and model before every inference request.
        A report of the setup (``wait=False``) reads it without waiting for the changes."""
        if not wait:
            return await self._ai_connection(connection)
        async with self.changes:
            return await self._ai_connection(connection)

    async def _ai_connection(self, connection: Connection) -> Connection:
        current = await self.connection(connection.user_id)
        if not connection.same_settings(current):
            raise PlaylistError("The saved AI connection changed. Generate the playlist again.")
        principal = await self.client.principal(current)
        if current.use_shared_ai:
            choices = await self.ai_choices(current.user_id)
            if not choices["available"]:
                raise PlaylistError("An administrator has turned server AI off.")
            if choices["model"] and choices["model"] not in choices["allowed_models"]:
                raise PlaylistError(
                    "Your selected AI model is no longer approved. Choose another model "
                    "or use the administrator's default."
                )
            current = Connection.model_validate(
                {**current.model_dump(), "model": choices["model"] or current.model}
            )
        elif current.backend != "none" and not principal.is_admin:
            raise PlaylistError(
                "Only administrators can use a private host AI connection. "
                "Select server AI in Playlists."
            )
        self.curator.require_connection(current)
        return current

    def notify(self) -> None:
        self.wake.set()

    async def run(self) -> None:
        # Selection was not frozen: restart cannot safely claim its AI result survived.
        interrupted = await self.repo.store.fetchall(
            "SELECT mix,automatic,data FROM playlist_runs WHERE state='generating'"
        )
        for row in interrupted:
            data = json.loads(row["data"])
            # As a failure: an agent's tracks leave the playlist's own refreshes as they are.
            if row["automatic"] or (data.get("publish_after_generation") and not data.get("agent")):
                await self.repo.store.execute(
                    "UPDATE playlist_mixes SET enabled=0 WHERE id=?", [row["mix"]]
                )
        await self.repo.store.execute(
            "UPDATE playlist_runs SET state='failed',"
            "error='Selection was interrupted. Generate the playlist again.'"
            " WHERE state='generating'"
        )
        self.working = True
        try:
            while True:
                self.wake = anyio.Event()
                try:
                    await self.tick()
                except Exception as exc:
                    # Database/downstream failures never terminate the scheduler permanently.
                    log.warning("playlist scheduler: %s", type(exc).__name__)
                with anyio.move_on_after(30):
                    await self.wake.wait()
        finally:
            self.working = False

    async def preferences(self, owner: str) -> Settings:
        return await self.taste.steering.settings(owner) if self.taste else Settings()

    async def loosen(self, owner: str, ident: str) -> None:
        await refresh.loosen(self, owner, ident)

    async def check_new_music(self, owner: str, new_music: str) -> None:
        """A frozen selection keeps the schedule it was made for. Caller holds changes."""
        if (await self.preferences(owner)).new_music == new_music:
            return
        pending = await self.repo.store.fetchone(
            "SELECT 1 FROM playlist_runs r JOIN playlist_mixes m ON m.id=r.mix"
            " WHERE m.owner=? AND json_extract(m.definition,'$.new_from_artists')=1"
            " AND r.state IN ('generating','publishing','preview','uncertain') LIMIT 1",
            [owner],
        )
        if pending:
            raise PlaylistError("Finish the current release mix before changing its schedule.")

    async def tick(self) -> None:
        # The application writer lock excludes another process; a single worker excludes
        # competing playlist writes. A missed interval causes one refresh, never a backlog.
        # Recheck schedules between rounds, including while imports keep requeuing.
        while True:
            async with self.changes:
                due = await self.repo.store.fetchall(
                    "SELECT * FROM playlist_mixes WHERE enabled=1 AND due<=?", [time.time()]
                )
                for row in due:
                    definition = Definition.model_validate_json(row["definition"])
                    if not definition.interval:
                        continue
                    # A scheduled shortfall holds the last publication until the next
                    # refresh. A preview requested by the person always waits for them.
                    await self.repo.store.execute(
                        "UPDATE playlist_runs SET state='discarded' WHERE mix=? AND automatic=1"
                        " AND state='preview' AND json_extract(data,'$.short')=1"
                        " AND json_extract(data,'$.publish_after_generation')=1",
                        [row["id"]],
                    )
                    try:
                        await self.repo.enqueue(row["id"], automatic=True)
                    except PlaylistError:
                        continue
                    await self.repo.store.execute(
                        "UPDATE playlist_mixes SET due=? WHERE id=?",
                        [time.time() + definition.interval, row["id"]],
                    )
            pending = await self.repo.store.fetchall(
                "SELECT id FROM playlist_runs WHERE state IN ('queued','publishing')"
                " AND COALESCE(json_extract(data,'$.retry_at'), 0) <= ? ORDER BY created",
                [time.time()],
            )
            if not pending:
                break
            for row in pending:
                await self.process(row["id"])

    async def process(self, ident: str) -> None:
        async with self.worker:
            await self._process(ident)

    async def _process(self, ident: str) -> None:
        run = await self.repo.run(ident)
        if run["state"] not in ("queued", "publishing"):
            return
        mix_row = await self.repo.store.fetchone(
            "SELECT * FROM playlist_mixes WHERE id=?", [run["mix"]]
        )
        if not mix_row:
            return
        mix = dict(mix_row)
        data = run["data"]
        stage = "authorization"
        progress: dict[str, Any] = {}
        try:
            with anyio.fail_after(self.settings.run_seconds):
                connection = await self.connection(mix["owner"])
                await self.requests.guard(mix, data)
                if run["state"] == "queued":
                    async with self.changes:
                        # Authorization can wait while a dashboard action pauses or
                        # discards this run. Preserve its current choices and state.
                        run = await self.repo.run(ident)
                        if run["state"] != "queued":
                            return
                        mix = await self.repo.mix(mix["id"], connection.user_id)
                        data = run["data"]
                        if run["automatic"] and not mix["enabled"]:
                            await self.repo.update(ident, "discarded", data)
                            return
                        await self.repo.update(ident, "generating", data)
                    stage = "selection"
                    if Definition.model_validate_json(mix["definition"]).mode == "import":
                        data = await self.imports.resolve(connection, mix, ident, data)
                        if data is None:
                            await self.imports.requeue(ident)
                            return
                    else:
                        progress = data.get("progress", {})
                        data = await self.generate(connection, {**mix, "progress": progress})
                    async with self.changes:
                        current = await self.repo.run(ident)
                        connected = await self.repo.connection(connection.user_id)
                        if current["state"] != "generating" or not connection.same_settings(
                            connected
                        ):
                            if current["state"] == "generating":
                                raise PlaylistError(
                                    "The connection changed. Generate the playlist again.",
                                )
                            return
                        # Who asked for the run (``Requests.guard``) stays known with it.
                        for key in ("actor", "agent", "target_count", "suggestions"):
                            if key in current["data"] and key not in data:
                                data[key] = current["data"][key]
                        # Also the grants the new selection relied on, before it is saved.
                        await self.requests.guard(mix, data)
                        mix = await self.repo.mix(mix["id"], connection.user_id)
                        if run["automatic"] and not mix["enabled"]:
                            await self.repo.update(ident, "discarded", data)
                            return
                        # Freeze both the music and the owner's current publication /
                        # refresh choices before entering the existing publisher.
                        publish = current["data"].get("publish_after_generation") is True
                        data["publish_after_generation"] = publish
                        data["enable_after"] = current["data"].get("enable_after", False)
                        rules = self.rules(Definition.model_validate(data["definition"]), data)
                        settings = await self.preferences(mix["owner"])
                        postponed = ""
                        if (
                            rules.new_from_artists
                            and not data["selected"]
                            and not data.get("clear_inbox")
                        ):
                            postponed = "No new songs from your artists yet."
                        elif reason := refresh.empty_reason(data, rules, settings):
                            data["empty_reason"] = reason
                            if (
                                publish
                                and rules.interval
                                and not rules.review_before_publishing
                                and (run["automatic"] or data["enable_after"])
                            ):
                                postponed = f"{reason} This mix will check again on schedule."
                        if postponed:
                            # Keep the last edition. Save a newly requested schedule and
                            # release the empty run together, so the next check can run.
                            async with self.repo.store.transaction() as db:
                                if data["enable_after"] and rules.interval:
                                    await db.execute(
                                        "UPDATE playlist_mixes SET enabled=1,due=? WHERE id=?",
                                        [time.time() + rules.interval, mix["id"]],
                                    )
                                await db.execute(
                                    "UPDATE playlist_runs SET state='postponed',data=?,error=?"
                                    " WHERE id=?",
                                    [json.dumps(data), postponed, ident],
                                )
                            return
                        if refresh.completion(data, rules, settings):
                            publish = False
                        if "addition" in current["data"]:  # added tracks: its key stays known
                            data["addition"] = current["data"]["addition"]
                        if run["automatic"] and "publish_after_generation" not in current["data"]:
                            await self.repo.store.execute(
                                "UPDATE playlist_mixes SET enabled=0 WHERE id=?", [mix["id"]]
                            )
                        async with self.repo.store.transaction() as db:
                            # The generated title and selections become durable together.
                            # Never change the original request input or its replay hash.
                            if Definition.model_validate_json(mix["definition"]).auto_name:
                                await db.execute(
                                    "UPDATE playlist_mixes SET definition=? WHERE id=?",
                                    [json.dumps(data["definition"]), mix["id"]],
                                )
                            await db.execute(
                                "UPDATE playlist_runs SET state=?,data=?,error='' WHERE id=?",
                                ["publishing" if publish else "preview", json.dumps(data), ident],
                            )
                    if not publish:
                        return
                if Definition.model_validate_json(mix["definition"]).mode == "import":
                    stage = "publication"
                    await self.imports.publish(connection, mix, ident, data)
                    return
                async with self.changes:
                    current = await self.repo.run(ident)
                    connected = await self.repo.connection(connection.user_id)
                    if current["state"] != "publishing":
                        return
                    if not connection.same_settings(connected):
                        raise PlaylistError(
                            "The connection changed. Retry with the current connection."
                        )
                    mix = await self.repo.mix(mix["id"], connection.user_id)
                    data = current["data"]
                    stage = "publication"
                    await self.requests.guard(mix, data)
                    await self.publish(connection, mix, ident, data)
        except Exception as exc:
            # A stored intent may have reached Navidrome. Do not describe that as an
            # unchanged playlist or issue a fresh creation after an ambiguous answer.
            async with self.changes:
                try:
                    current = await self.repo.run(ident)
                except PlaylistError:
                    return  # Explicit disconnect deleted this owner's private state.
                if current["state"] not in ("generating", "publishing", "queued"):
                    return
                data = current["data"]
                limited = isinstance(exc, (CatalogRateLimited, refresh.WaitingForReleases)) or (
                    isinstance(exc, CatalogError) and exc.kind == "rate_limited"
                )
                if (
                    limited
                    and not data.get("intent")
                    and current["state"] in ("generating", "publishing")
                ):
                    now = time.time()
                    delay = (exc.retry_after if isinstance(exc, CatalogError) else None) or 60
                    until = data.setdefault("retry_until", now + MAX_CATALOG_WAIT)
                    retry = now + max(30, delay)
                    if retry <= until:
                        if progress and current["state"] == "generating":
                            data["progress"] = progress
                        data["retry_at"] = retry
                        state = "queued" if current["state"] == "generating" else "publishing"
                        await self.repo.update(ident, state, data)
                        return
                log.warning("playlist run failed: stage=%s error=%s", stage, type(exc).__name__)
                for key in ("progress", "retry_at", "retry_until"):
                    data.pop(key, None)
                if isinstance(exc, Unresolved):
                    # Each explicit track's outcome, for the caller to replace the others.
                    data = {**data, "curation": {"tracks": exc.tracks}}
                uncertain = bool(data.get("intent"))
                if limited and not uncertain and run["automatic"]:
                    await self.repo.update(
                        ident,
                        "postponed",
                        data,
                        "The catalog is unavailable. The mix will try again next time.",
                    )
                    return
                if isinstance(exc, DailyLimit) and not uncertain:
                    # The account's daily cap on adding left nothing to publish: no
                    # failure. The playlist and its schedule stay as they are; a scheduled
                    # refresh is put off (its next one tries again), a run someone asked
                    # for says why and can be retried.
                    if run["automatic"]:
                        await self.repo.update(ident, "postponed", data, POSTPONED)
                    else:
                        await self.repo.update(ident, "failed", data, str(exc))
                    return
                error = (
                    str(exc)
                    if isinstance(exc, PlaylistError)
                    else "The run could not finish. Check the connections and retry."
                )
                await self.repo.update(ident, "uncertain" if uncertain else "failed", data, error)
                # An agent's tracks that failed leave the playlist's own refreshes as they are.
                if run["automatic"] or (
                    data.get("publish_after_generation") and not data.get("agent")
                ):
                    await self.repo.store.execute(
                        "UPDATE playlist_mixes SET enabled=0 WHERE id=?", [mix["id"]]
                    )

    @staticmethod
    def rules(definition: Definition, data: dict[str, Any]) -> Definition:
        """What a run's selection is chosen and checked by: the mix's definition, or for
        tracks an agent chose for a described playlist or a discovery mix, those tracks."""
        agent = data.get("agent") or {}
        return Definition.model_validate(agent["rules"]) if "rules" in agent else definition

    async def generate(self, connection: Connection, mix: dict[str, Any]) -> dict[str, Any]:
        """A selection for the mix's run at work. That run's own data can carry an agent's
        tracks (``agent``): they replace the playlist's songs or edit them, whatever kind of
        playlist it is."""
        working = await self.repo.store.fetchone(
            "SELECT data FROM playlist_runs WHERE mix=? AND state='generating'"
            " ORDER BY created DESC LIMIT 1",
            [mix["id"]],
        )
        run: dict[str, Any] = json.loads(working["data"]) if working else {}
        progress = mix.get("progress")
        definition = Definition.model_validate_json(mix["definition"])
        agent = run.get("agent")
        rules = self.rules(definition, run)
        baseline = ""
        original_name = ""
        edits: Edits | None = None  # a refresh: the owner's edits of its playlist
        playlist: dict[str, Any] = {}
        if mix["playlist_id"]:
            playlist = await self.client.playlist(connection, mix["playlist_id"])
            baseline = fingerprint(playlist)
            original_name = playlist["name"]
            learned: tuple[list[Track], list[Track]] = ([], [])
            if agent and agent.get("baseline", baseline) != baseline:
                raise PlaylistError(
                    "The playlist changed after this edit was asked for. Read it again and "
                    "send the edit again."
                )
            changed = bool(mix["published"]) and baseline != mix["published"]
            if definition.mode == "tracks" and changed and not agent:
                # Added tracks republish the whole list; never over the owner's edits.
                raise PlaylistError(EDITED)
            if changed:
                learned = await learn_edits(self, connection, mix, playlist)
            edits = await remembered_edits(self.repo.store, mix["id"])
            edits.learned_removed, edits.learned_added = learned
        if agent and agent["kind"] == "edit":
            return await self.edited(connection, mix, run, playlist, baseline, edits)
        if agent or definition.mode != "discovery":
            if rules.mode == "prompt":
                self.requests.usable_ai(connection)

            async def authorize() -> None:
                if not connection.same_settings(await self.repo.connection(connection.user_id)):
                    raise PlaylistError(
                        "The connection changed. Retry with the current connection."
                    )
                await self.requests.guard(mix, run)

            async def library() -> bool:
                if "actor" in run:  # what the one who asked for this run may read
                    return await self.requests.grants_library(run["actor"])
                return await self.requests.reads_library(mix["id"])

            curated = await generate_prompt(
                self,
                connection,
                rules,
                progress=progress,
                authorize=authorize,
                own=mix["playlist_id"] or "",
                edits=edits,
                library=library,
                kept=await self.published_tracks(mix["id"], definition)
                if definition.mode == "tracks" and not agent
                else None,
            )
            if rules.mode == "tracks":
                self.requests.credit_suggestions(run, curated.selected, curated.curation)
            if definition.auto_name and not agent:
                definition = definition.model_copy(
                    update={"name": curated.name, "auto_name": False}
                )
            data = await self.freeze(
                definition,
                curated.selected,
                baseline,
                original_name,
                history_from=0,
                history_count=0,
                skipped=curated.skipped,
            )
            if curated.curation:
                data["curation"] = curated.curation
            if edits is not None:
                data["edits"] = edits.summary()
            return data
        if definition.new_from_artists:
            picks, rolling = await refresh.from_artists(self, connection, definition, edits)
            data = await self.freeze(
                definition,
                picks,
                baseline,
                original_name,
                history_from=0,
                history_count=0,
                skipped=0,
            )
            if rolling and not picks and playlist.get("entry") and baseline == mix["published"]:
                data["clear_inbox"] = True
            return data
        from shijhon.playlists.discovery import discover, history_inputs

        listens, first, recent, repeats = await history_inputs(
            self, connection, definition, mix["id"]
        )
        excluded: dict[str, int] = {}
        selected, skipped = await discover(
            self,
            connection,
            definition,
            listens,
            recent=recent,
            repeats=repeats,
            edits=edits,
            diagnostics=excluded,
            progress=progress,
        )
        data = await self.freeze(
            definition,
            selected,
            baseline,
            original_name,
            history_from=first,
            history_count=len(listens),  # listens, or songs for Navidrome's plays
            skipped=skipped,
        )
        data["history_source"] = connection.listens_source
        data["history_complete"] = is_complete(listens)
        if "eligible_count" in excluded:
            data["eligible_count"] = excluded.pop("eligible_count")
        if excluded:
            data["excluded"] = excluded
        if edits is not None:
            data["edits"] = edits.summary()
        return data

    async def published_tracks(
        self, mix: str, definition: Definition
    ) -> dict[int, tuple[Track, dict[str, Any]]]:
        """The explicit tracks the latest publication has at positions whose input is
        unchanged: as the library has them now (their native songs), with their report
        entries. Added tracks leave what is published as it is."""
        row = await self.repo.store.fetchone(
            "SELECT data FROM playlist_runs WHERE mix=? AND state='published'"
            " ORDER BY created DESC LIMIT 1",
            [mix],
        )
        if row is None:
            return {}
        data = json.loads(row["data"])
        before = Definition.model_validate(data["definition"]).tracks
        published = iter(zip(data.get("selected", []), data.get("native_ids", []), strict=True))
        kept = {}
        for entry in data.get("curation", {}).get("tracks", []):
            if entry.get("outcome") == "unresolved":
                continue
            song, native_id = next(published)
            position = entry["position"]
            same = position <= min(len(definition.tracks), len(before)) and (
                definition.tracks[position - 1] == before[position - 1]
            )
            if same:
                track = Track.model_validate(song).model_copy(
                    update={"id": native_id, "release": ""}
                )
                kept[position] = (track, entry)
        return kept

    async def edited(
        self,
        connection: Connection,
        mix: dict[str, Any],
        run: dict[str, Any],
        playlist: dict[str, Any],
        baseline: str,
        edits: Edits | None,
    ) -> dict[str, Any]:
        """An agent's edit of the published playlist: the songs it keeps, in its order, as
        Navidrome has them now. The songs it removed are remembered at publication, as the
        owner's own removals are."""
        definition = Definition.model_validate_json(mix["definition"])
        agent = dict(run["agent"])
        selected = []
        for ident in agent["order"]:
            await self.requests.guard(mix, run)
            selected.append(await self.native_track(connection, ident, library_bound=True))
        gone = set(agent["removed"])
        removed = {t.id: t for t in entries(playlist.get("entry")) if t.id in gone}
        tracks = self.rules(definition, run).tracks
        data = await self.freeze(
            definition,
            selected,
            baseline,
            str(playlist.get("name", "")),
            history_from=0,
            history_count=0,
            skipped=0,
        )
        data["curation"] = {
            "tracks": [
                {
                    "position": n,
                    "input": wanted.model_dump(),
                    "outcome": "resolved",
                    "song": {"artist": s.artist, "title": s.title, "album": s.album},
                }
                for n, (wanted, s) in enumerate(zip(tracks, selected, strict=True), 1)
            ]
        }
        data["agent"] = agent | {"removed_tracks": [t.model_dump() for t in removed.values()]}
        if edits is not None:
            data["edits"] = edits.summary()
        return data

    async def freeze(
        self,
        definition: Definition,
        selected: list[Track],
        baseline: str,
        original_name: str,
        *,
        history_from: int,
        history_count: int,
        skipped: int,
        addons: bool = False,
    ) -> dict[str, Any]:
        """``addons`` (imports): releases of the add-ons' catalogs too."""
        releases = []
        for ref in sorted({s.release for s in selected if s.release}):
            catalog = await self.catalog_of(CatalogRef.parse(ref).catalog, addons=addons)
            if catalog is None:
                if addons:
                    raise PlaylistError(
                        "The catalog of a matched release is unavailable. Retry matching."
                    )
                continue
            album = await catalog.album(CatalogRef.parse(ref).id)
            releases.append(
                {
                    "ref": ref,
                    "title": album.title,
                    "artist": album.artist,
                    "tracks": len(album.tracks),
                    "fingerprint": release_fingerprint(album),
                }
            )
        return {
            "definition": definition.model_dump(),
            "selected": [s.model_dump() for s in selected],
            "baseline": baseline,
            "original_name": original_name,
            "releases": releases,
            "history_from": history_from,
            "history_count": history_count,
            "skipped": skipped,
            "native_ids": [],
            "intent": "",
            "created_id": "",
        }

    async def daily_standing(self, user_id: str) -> dict[str, Any] | None:
        """Where the account stands with the daily cap on adding, for an agent: None while
        no cap is set or the account is an administrator."""
        cap = self.commits.engine.daily_cap if self.commits is not None else None
        standing = await cap.standing(user_id) if cap is not None else None
        if standing is None:
            return None
        return {
            "limit": standing.limit,
            "added_in_last_24_hours": standing.used,
            "left": standing.left,
            **(
                {
                    "next_free_at": time.strftime(
                        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(standing.frees_at)
                    )
                }
                if standing.frees_at is not None
                else {}
            ),
        }

    async def catalog_of(self, key: str, *, addons: bool = False) -> Catalog | None:
        """The catalog of the items with the key ``key``: the installation's, else - for
        imports (``addons``) - the catalog of the enabled add-on with that key."""
        if self.catalog is not None and self.catalog.key == key:
            return self.catalog
        if addons and self.addons is not None:
            return await self.addons.by_key(key)
        return None

    async def matched_edition(self, track: Track) -> Track | None:
        """Prefer a confidently equivalent recording in the existing album plan.

        Freeze that edition during selection, so publication's release approval
        still covers exactly the release the normal fill path will add. Owned album
        plans are the catalog's: a release of an add-on's catalog stays as it is.
        """
        if not track.release or not self.catalog or not self.commits or not self.commits.owned:
            return track
        if CatalogRef.parse(track.release).catalog != self.catalog.key:
            return track
        release = await self.catalog.album(CatalogRef.parse(track.release).id)
        planned = await self.commits.owned.matched_release(release)
        if planned is None or planned.ref == release.ref:
            return track
        fresh = await self.catalog.album(planned.ref.id)
        if release_fingerprint(fresh) != release_fingerprint(planned):
            return None
        matches = []
        for song in fresh.tracks:
            candidate = track.model_copy(
                update={
                    "id": song_id(song.ref),
                    "release": str(fresh.ref),
                    "album": fresh.title,
                    "artist": song.artist,
                    "title": song.title,
                    "duration": song.seconds,
                    "isrc": song.isrc or "",
                    "explicit": song.explicit,
                    "clean": song.clean,
                }
            )
            if (
                track.isrc
                and candidate.isrc == track.isrc
                and candidate.explicit == track.explicit
                and candidate.clean == track.clean
                and same_recording(track.model_dump(), candidate)
            ):
                matches.append(candidate)
        # A release's duplicate or uncorroborated recording is not a safe substitute.
        return matches[0] if len(matches) == 1 else None

    async def check_tracks(
        self,
        connection: Connection,
        selected: list[Track],
        approved: dict[str, str],
        *,
        library_bound: bool = False,
        authorize: Callable[[], Awaitable[None]] | None = None,
        addons: bool = False,
        leave_out: dict[str, str] | None = None,
        left_for: frozenset[str] = LEFT_OUT,
        partly: bool = False,
    ) -> list[str]:
        """``addons`` (imports): recordings of the add-ons' catalogs too, added from
        those catalogs. ``leave_out`` (explicit tracks): a recording the library refuses
        for its album (``left_for``: ``LEFT_OUT``) is left out instead of failing the
        selection; its ID goes in with the reason, and the IDs returned are those of the
        others. What is added to the library is added for the connection's account, under
        its daily cap on adding: the places for the releases new to the library are taken
        in one step, in the order of the songs, before the first is written
        (``_take_places``). Songs of releases beyond the room are left out (with
        ``leave_out``); else nothing is written and the selection is refused
        (``DailyLimit``) - or, ``partly`` (an import, which goes on from where it
        stopped), what fits is written first."""
        mapping: dict[str, str] = {}
        catalog_ids: set[str] = set()
        others: dict[str, Catalog] = {}  # the add-ons' catalogs, by key
        for song in selected:
            cid = CatalogId.parse(song.id)
            if cid:
                catalog = await self.catalog_of(cid.ref.catalog, addons=addons)
                if catalog is None or not self.commits:
                    raise PlaylistError("The catalog connection is unavailable.")
                try:
                    if catalog is self.catalog:
                        track = await catalog.song(cid.ref.id)
                    else:
                        # No request for one song (and none remembered after a restart):
                        # the song as its release lists it now.
                        answer = await listed(catalog, cid.ref, song.release)
                        if answer is None:
                            raise CatalogError("not_found", "the release does not list it")
                        track = answer[0]
                        others[catalog.key] = catalog
                except CatalogError as exc:
                    if exc.kind == "rate_limited" and not addons:
                        raise
                    log.warning("playlist preparation failed: category=recording_unavailable")
                    raise PlaylistError(
                        _with_track(
                            "A selected catalog recording is no longer available. Generate again.",
                            song,
                        )
                    ) from None
                # Never quietly publish a new version under the same catalog identifier.
                if (
                    track.artist != song.artist
                    or track.title != song.title
                    or track.seconds != song.duration
                    or (track.isrc or "") != song.isrc
                    or track.explicit != song.explicit
                    or track.clean != song.clean
                    or str(track.album or "") != song.release
                ):
                    log.warning("playlist preparation failed: category=selection_changed")
                    raise PlaylistError(
                        _with_track("A selected recording changed. Generate again.", song)
                    )
                catalog_ids.add(song.id)
        # Keep release approval and fresh authorization task-local through commits,
        # first-use fills and restorations; the engine checks again after its waits.
        if catalog_ids:
            assert self.commits is not None
            if library_bound:
                await self.client.validate(connection)

            def check(release: CatalogRelease) -> None:
                if approved.get(str(release.ref)) != release_fingerprint(release):
                    raise MaterializeError("the release differs from the saved selection")

            authorization = (
                self.commits.engine.guard_writes(
                    authorize or (lambda: self.client.validate(connection))
                )
                if library_bound
                else nullcontext()
            )
            with (
                self.commits.engine.guard_materializations(check),
                authorization,
                adding_for(connection.user_id),
            ):
                async with AsyncExitStack() as taken:
                    # The places under the account's daily cap, in the playlist's order,
                    # before the first release is written.
                    beyond = await self._take_places(
                        taken,
                        selected,
                        catalog_ids,
                        leave_out if CATEGORY in left_for else None,
                        partly,
                    )
                    try:
                        while True:
                            try:
                                mapping = await self.commits.natives(catalog_ids, catalogs=others)
                                break
                            except CommitError as refused:
                                if (
                                    leave_out is None
                                    or refused.category not in left_for
                                    or refused.item not in catalog_ids
                                    or len(selected) - len(leave_out) <= 1  # none would stay
                                ):
                                    raise
                                # One track the library refuses; the others are asked again.
                                log.warning(
                                    "playlist track left out: category=%s", refused.category
                                )
                                leave_out[refused.item] = refused.category
                                catalog_ids.discard(refused.item)
                                # The account's daily cap refuses the same tracks when asked
                                # again: those of this round are left out with it.
                                for other in refused.also:
                                    if (
                                        other.category == "daily_limit"
                                        and "daily_limit" in left_for
                                        and other.item in catalog_ids
                                        and len(selected) - len(leave_out) > 1
                                    ):
                                        leave_out[other.item] = other.category
                                        catalog_ids.discard(other.item)
                                if not catalog_ids:
                                    mapping = {}
                                    break
                    except CommitError as exc:
                        if exc.category in _PREPARATION_ERRORS:
                            category = exc.category
                            error = _PREPARATION_ERRORS[category]
                        elif exc.category == "album_collision" or exc.message.endswith(
                            "the placeholders joined another album"
                        ):
                            category = "album_collision"
                            error = COLLISION
                        elif exc.category == "owned_fill" or exc.message == (
                            "could not add the album's missing songs"
                        ):
                            category = "owned_fill"
                            error = (
                                "A selected track belongs to an album whose missing songs could "
                                "not be added now. Retry this selection later; if it keeps "
                                "failing, an administrator can look at that album."
                            )
                        else:
                            category = "library_preparation"
                            error = (
                                "Some selected tracks could not be prepared in the library. "
                                "Retry this selection later."
                            )
                        # The original error can contain private adapter details. Log only
                        # our fixed category and retain the frozen selection for recovery.
                        log.warning("playlist preparation failed: category=%s", category)
                        affected = next((s for s in selected if s.id == exc.item), None)
                        if affected is None and len(selected) == 1:
                            affected = selected[0]
                        if affected is not None:
                            error = _with_track(error, affected)
                        raise (DailyLimit if category == CATEGORY else PlaylistError)(
                            error
                        ) from None
                    if beyond is not None:
                        # (an import: what fitted is in the library; it goes on from here)
                        raise DailyLimit(_with_track(_PREPARATION_ERRORS[CATEGORY], beyond))
        if leave_out:
            selected = [s for s in selected if s.id not in leave_out]
        ids = [mapping.get(s.id, s.id) for s in selected]
        for song, native_id in zip(selected, ids, strict=True):
            native = await self.native_track(connection, native_id, library_bound=library_bound)
            if not same_recording(song.model_dump(), native):
                raise PlaylistError(
                    "A resolved library track differs from the selection. The playlist was kept."
                )
        return ids

    async def _take_places(
        self,
        taken: AsyncExitStack,
        selected: list[Track],
        catalog_ids: set[str],
        leave_out: dict[str, str] | None,
        partly: bool,
    ) -> Track | None:
        """The publication's places under its account's daily cap (kept until ``taken``
        closes): for the releases of ``catalog_ids`` that are not in the library, in the
        order their songs come in the playlist. All fit: None. ``leave_out``: the songs of
        the releases beyond the room go there (and out of ``catalog_ids``), in that order;
        when none would stay, ``DailyLimit``. ``partly``: those songs leave ``catalog_ids``
        and the first is returned (the caller stops with it once the others are written).
        Neither: ``DailyLimit`` when not all fit - nothing is taken."""
        assert self.commits is not None
        cap = getattr(self.commits.engine, "daily_cap", None)
        if cap is None or not cap.on or await cap.limited() is None:
            return None
        new: list[tuple[Track, str]] = []
        for song in selected:
            cid = CatalogId.parse(song.id)
            if cid is None or song.id not in catalog_ids or not song.release:
                continue
            if await self.commits.materialized.song(cid.ref) is not None:
                continue
            release = CatalogRef.parse(song.release)
            if await self.commits.materialized.album(release) is None and (
                await self.commits.counted(release)
            ):
                new.append((song, song.release))
        if not new:
            return None
        partial = leave_out is not None or partly
        refs = list(dict.fromkeys(ref for _, ref in new))
        tried = await taken.enter_async_context(AsyncExitStack())
        try:
            got = await tried.enter_async_context(cap.places(refs, partial=partial))
        except MaterializeError:
            got = None
        if got is None or got.refused:
            # Not all fit (also when another request took the room since): those that
            # complete an owned album of the person's after all - the background check may
            # not have saved its match - take no place, asked before any song is left out;
            # then the places are taken again for the others.
            await tried.aclose()  # (the places taken are given back first)
            completing = [r for r in refs if await self.commits.completes_own(CatalogRef.parse(r))]
            new = [(song, ref) for song, ref in new if ref not in completing]
            if not new:
                return None
            try:
                got = await taken.enter_async_context(
                    cap.places([ref for _, ref in new], partial=partial)
                )
            except MaterializeError:
                raise DailyLimit(_PREPARATION_ERRORS[CATEGORY]) from None
        over = set(got.refused)
        beyond = [song for song, ref in new if ref in over]
        if not beyond:
            return None
        log.warning("playlist tracks beyond the daily cap: %d", len(beyond))
        if leave_out is None:
            for song in beyond:
                catalog_ids.discard(song.id)
            return beyond[0]
        for song in beyond:
            if len(selected) - len(leave_out) <= 1:  # none would stay
                raise DailyLimit(_with_track(_PREPARATION_ERRORS[CATEGORY], song))
            leave_out[song.id] = CATEGORY
            catalog_ids.discard(song.id)
        return None

    async def native_track(
        self,
        connection: Connection,
        ident: str,
        *,
        library_bound: bool,
    ) -> Track:
        # The owner-authenticated API verifies accessibility. Native metadata verifies
        # the installation's exact library too, including on recovery after a move.
        answer = (await self.client.call(connection, "getSong", [("id", ident)]))["song"]
        if answer.get("id") != ident:
            raise PlaylistError("The native recording identity could not be verified.")
        if library_bound:
            try:
                metadata = await self.client.native.song(ident)
            except NavidromeError:
                raise PlaylistError("The recording's library could not be verified.") from None
            if not metadata or metadata.get("libraryId") != self.client.native.library_id:
                raise PlaylistError("A selected recording is no longer in this library.")
        return native_track(answer)

    async def publish(
        self, connection: Connection, mix: dict[str, Any], ident: str, data: dict[str, Any]
    ) -> None:
        """A playlist published: its intent, Navidrome's change and its identity span both
        databases, so it runs inside the backup fence (``locks.Pause``)."""
        async with fenced(self.fence):
            await self._publish_fenced(connection, mix, ident, data)

    async def _publish_fenced(
        self, connection: Connection, mix: dict[str, Any], ident: str, data: dict[str, Any]
    ) -> None:
        await self.client.validate(connection)
        definition = Definition.model_validate(data["definition"])
        if definition != Definition.model_validate_json(mix["definition"]):
            raise PlaylistError("This selection uses previous mix rules. Generate again.")
        selected = [Track.model_validate(s) for s in data["selected"]]
        if definition.mode == "import":
            await self.imports.publish(connection, mix, ident, data)
            return
        rules = self.rules(definition, data)
        edit = (data.get("agent") or {}).get("kind") == "edit"
        # (an addition keeps the repeats an edit kept: ``explicit_tracks``)
        kept = bool(data.get("curation", {}).get("kept_repeats"))
        clear = not selected and rules.new_from_artists and data.get("clear_inbox") is True
        if data.get("restored_from"):
            await editions.verify_restore(self, mix, data, selected)
        elif not (clear and mix["playlist_id"]):
            validate(selected, rules, repeats=edit or kept, partial=True)
        if not data.get("intent") and data.get("short") and not data.get("confirm_short"):
            await self.repo.update(ident, "preview", data)
            return
        target = data.get("created_id") or mix["playlist_id"]
        current: dict[str, Any] | None = None
        if target:
            current = await self.client.playlist(connection, target)
        elif data.get("intent") == "create":
            # Creating a playlist has no idempotency key. Only the persisted random
            # provisional name + owner + exact contents can conclusively reconcile it.
            listing = await self.client.call(connection, "getPlaylists")
            matches = [
                p
                for p in listing.get("playlists", {}).get("playlist", [])
                if p.get("name") == data["provisional"] and p.get("owner") == connection.username
            ]
            if len(matches) != 1:
                raise PlaylistError(
                    "Playlist creation has an uncertain result. Recheck after Navidrome recovers;"
                    " no second playlist will be created."
                )
            target = matches[0]["id"]
            current = await self.client.playlist(connection, target)
            data["created_id"] = target
            await self.repo.update(ident, "publishing", data)
        ids = data.get("native_ids", [])
        if data.get("intent"):
            if current and [s["id"] for s in current.get("entry", [])] == ids:
                await self.finish(connection, mix, ident, data, current)
                return
            if not target or not current or fingerprint(current) != data["baseline"]:
                raise PlaylistError(
                    "The saved playlist differs from both the selection and the publication intent."
                    " Shijhon has stopped to preserve it."
                )
        elif current and fingerprint(current) != data["baseline"]:
            raise PlaylistError(
                "The playlist changed after selection. Shijhon has kept those edits."
            )
        if not ids:
            if self.catalog:
                fresh = (
                    self.catalog.inner if isinstance(self.catalog, CachedCatalog) else self.catalog
                )
                for expected in data.get("releases", []):
                    album = await fresh.album(CatalogRef.parse(expected["ref"]).id)
                    if release_fingerprint(album) != expected["fingerprint"]:
                        raise PlaylistError(
                            "A selected release changed. Generate again before adding it."
                        )
            approved = {r["ref"]: r["fingerprint"] for r in data.get("releases", [])}

            async def authorize() -> None:
                if not connection.same_settings(await self.repo.connection(connection.user_id)):
                    raise PlaylistError(
                        "The connection changed. Retry with the current connection."
                    )
                await self.requests.guard(mix, data)

            partial = rules.mode == "tracks" and not rules.require_all
            # Explicit tracks that must all be published are; any other selection goes
            # out without the songs the account's daily cap on adding left out.
            whole = rules.mode == "tracks" and rules.require_all
            refused: dict[str, str] = {}
            ids = await self.check_tracks(
                connection,
                selected,
                approved,
                library_bound=rules.mode != "discovery",
                authorize=authorize,
                leave_out=None if whole else refused,
                left_for=LEFT_OUT if partial else LIMIT_ONLY,
            )
            if refused:
                # Before any intent: the selection published is the one recovery keeps.
                selected = without_refused(data, selected, refused)
                if refresh.completion(data, rules, await self.preferences(mix["owner"])):
                    data.pop("confirm_short", None)
                    data["native_ids"] = ids
                    await self.repo.update(ident, "preview", data)
                    return
            data["native_ids"] = ids
            await self.repo.update(ident, "publishing", data)
        else:
            # Previously prepared IDs can disappear between a stop and its recovery.
            for song, native_id in zip(selected, ids, strict=True):
                native = await self.native_track(
                    connection, native_id, library_bound=rules.mode != "discovery"
                )
                if not same_recording(song.model_dump(), native):
                    raise PlaylistError("A prepared track is no longer the selected recording.")
        await self.client.validate(connection)
        if target:
            current = await self.client.playlist(connection, target)
            if fingerprint(current) != data["baseline"]:
                raise PlaylistError(
                    "The playlist changed while tracks were prepared. Shijhon has kept those edits."
                )
            data["intent"] = "replace"
            params = [("playlistId", target)]
        else:
            data["provisional"] = f"Shijhon preparing {secrets.token_hex(16)}"
            data["intent"] = "create"
            params = [("name", data["provisional"])]
        # Intent is durable BEFORE the remote mutation. Recovery never chooses new music.
        await self.repo.update(ident, "publishing", data)
        if clear:
            assert current is not None
            # An empty createPlaylist request is not a portable way to clear a list.
            await self.client.call(
                connection,
                "updatePlaylist",
                [*params, *(("songIndexToRemove", str(i)) for i in range(len(current["entry"])))],
            )
            reply = {}
        else:
            reply = await self.client.call(
                connection, "createPlaylist", [*params, *(("songId", i) for i in ids)]
            )
        if not target:
            target = reply["playlist"]["id"]
            data["created_id"] = target
            await self.repo.update(ident, "publishing", data)
        current = await self.client.playlist(connection, target)
        if [s["id"] for s in current.get("entry", [])] != ids:
            raise PlaylistError(
                "Navidrome's saved track order did not match the intended playlist."
                " Recheck this run before continuing."
            )
        await self.finish(connection, mix, ident, data, current)

    async def finish(
        self,
        connection: Connection,
        mix: dict[str, Any],
        ident: str,
        data: dict[str, Any],
        current: dict[str, Any],
    ) -> None:
        # Reconciliation of matching IDs must still confirm the frozen recordings.
        definition = Definition.model_validate(data["definition"])
        rules = self.rules(definition, data)
        selected = [Track.model_validate(s) for s in data["selected"]]
        for song, native_id in zip(selected, data["native_ids"], strict=True):
            native = await self.native_track(
                connection, native_id, library_bound=rules.mode != "discovery"
            )
            if not same_recording(song.model_dump(), native):
                raise PlaylistError("A saved playlist track is no longer the selected recording.")
        expected = (
            data["original_name"] if data.get("restored_from") else data["definition"]["name"]
        )
        if current["name"] != expected:
            original = (
                data.get("provisional") if data["intent"] == "create" else data.get("original_name")
            )
            if current["name"] == original:
                await self.client.call(
                    connection,
                    "updatePlaylist",
                    [("playlistId", current["id"]), ("name", expected)],
                )
                current = await self.client.playlist(connection, current["id"])
            if current["name"] != expected:
                raise PlaylistError(
                    "The playlist was renamed outside Shijhon. Recheck its state before continuing."
                )
        if [s["id"] for s in current.get("entry", [])] != data["native_ids"]:
            raise PlaylistError("The playlist changed before publication could be verified.")
        principal = None
        if self.published is not None:
            await self.client.validate(connection)
            principal = await self.client.principal(connection)
        async with self.repo.store.transaction() as db:
            if principal is not None and self.published is not None:
                await self.published(principal, selected, data["native_ids"], db)
            # Reconciliation can verify the same publication again after a restart.
            first_publication = "published_at" not in data
            data.setdefault("published_at", time.time())
            if (
                rules.mode == "discovery"
                and not rules.new_from_artists
                and not data.get("agent")
                and not data.get("restored_from")
            ):
                from shijhon.taste.feedback import mark_loves

                await mark_loves(
                    db, mix["owner"], selected, data["native_ids"], data["published_at"]
                )
            if self.exposures is not None and first_publication:
                await self.exposures.expose(
                    db,
                    str(mix["owner"]),
                    _exposure_source(definition, data),
                    ident,
                    [
                        Exposure(
                            native_id,
                            {
                                **song.numbers,
                                **({"source": song.source} if song.source else {}),
                                "score": song.score,
                                "unfamiliar": song.unfamiliar,
                            },
                            song.reason,
                            catalog_id=song.id if song.id != native_id else "",
                        )
                        for song, native_id in zip(selected, data["native_ids"], strict=True)
                    ],
                )
            agent = data.get("agent", {})
            if removed := agent.get("removed_tracks"):
                await removed_by_agent(
                    db, mix["id"], ident, [Track.model_validate(t) for t in removed]
                )
            if "definition" in agent:
                # An agent-curated playlist's new tracks become its own once published; a
                # discarded or failed change leaves the published list's definition.
                data["definition"] = agent["definition"]
                await db.execute(
                    "UPDATE playlist_mixes SET definition=? WHERE id=?",
                    [json.dumps(agent["definition"]), mix["id"]],
                )
            await db.execute(
                "UPDATE playlist_mixes SET playlist_id=?,published=?,due=?,"
                "enabled=CASE WHEN ? THEN 1 ELSE enabled END WHERE id=?",
                [
                    current["id"],
                    fingerprint(current),
                    mix["due"] if data.get("restored_from") else time.time() + definition.interval,
                    bool(data.get("enable_after")) and bool(definition.interval),
                    mix["id"],
                ],
            )
            preview_edits.published(data)
            await db.execute(
                "UPDATE playlist_runs SET state='published',data=?,error='' WHERE id=?",
                [json.dumps(data), ident],
            )


def _exposure_source(definition: Definition, data: dict[str, Any]) -> str:
    """What kind of publication the exposure log records: an agent's playlist, a
    described playlist or a discovery mix."""
    if data.get("agent") or definition.mode == "tracks":
        return "agent"
    return "described" if definition.mode == "prompt" else "mix"

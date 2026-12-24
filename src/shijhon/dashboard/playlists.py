"""Personal playlist/profile forms; host AI configuration requires an administrator."""

from __future__ import annotations

import contextlib
import csv
import hashlib
import json
import secrets
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from pydantic import SecretStr, ValidationError
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route

from shijhon.config import LOOPBACK_HOSTS
from shijhon.dashboard import editions, picker, sections
from shijhon.dashboard.auth import Session
from shijhon.dashboard.core import HEADERS
from shijhon.dashboard.discovery import lead_artist
from shijhon.dashboard.home import RELEASES, starters
from shijhon.dashboard.playlist_imports import Pages as ImportPages
from shijhon.dashboard.playlist_requests import Pages as RequestPages
from shijhon.dashboard.playlist_requests import confirm_short, edits_view
from shijhon.dashboard.saved import PLAYLIST_KEYS
from shijhon.dashboard.times import day
from shijhon.matching.normalize import fold
from shijhon.playlists import preview_edits
from shijhon.playlists.edits import forget, keep, remembered
from shijhon.playlists.model import (
    NO_SAVED_SIGN_IN,
    SIGN_IN_MESSAGES,
    Connection,
    Definition,
    PlaylistError,
    Track,
)
from shijhon.playlists.presets import PRESETS, preset_definition
from shijhon.playlists.repository import AI_FIELDS
from shijhon.playlists.service import Playlists
from shijhon.taste.genres import genres
from shijhon.taste.steering import Settings
from shijhon.taste.tuning import RELEASE_LIMIT

if TYPE_CHECKING:
    from shijhon.dashboard.app import Dashboard


# What a connected agent may do, by its permissions, in the words of its row.
AGENT_CAN = {
    "create": "make playlists",
    "status": "check playlist jobs",
    "steer": "steer suggestions",
    "ratings": "read your ratings",
    "library": "read your library",
    "history": "read your listening history",
    "settings": "choose your AI model",
    "downloads": "prepare playlist audio",
    "add": "add albums to your library",
    "admin": "decide how partly owned albums are completed and read the server's status",
}


LISTED = 100  # the account's Shijhon playlists listed, outstanding decisions first
# Reading and dismissing notices have the same account, library and latest-run
# boundaries as the playlist list. A failed earlier selection needs no action.
_FAILURES = """
    FROM playlist_failure_notices n
    JOIN playlist_runs a ON a.id=n.run
    JOIN playlist_mixes m ON m.id=a.mix
    LEFT JOIN playlist_requests r ON r.id=m.id
    LEFT JOIN playlist_imports i ON i.id=m.id
    WHERE m.owner=? AND (r.id IS NULL OR r.library=?) AND (i.id IS NULL OR i.library=?)
      AND a.state='failed' AND a.id=(
          SELECT id FROM playlist_runs WHERE mix=m.id ORDER BY created DESC LIMIT 1
      )
"""
UNFINISHED = ("queued", "generating", "publishing")  # work still running
# A playlist's latest run, in a few words, when it says more than "it is in your apps".
STATES = {
    "queued": "Working on it",
    "generating": "Working on it",
    "publishing": "Working on it",
    "preview": "Ready to review",
    "failed": "Needs attention",
    "uncertain": "Check publication",
    "postponed": "Put off",
}
CADENCES = {"daily": "Refreshes every day", "weekly": "Refreshes every week"}


def made(mode: str, creator: str | None, agent: str | None) -> str:
    """How a playlist was made, as its tag in the list."""
    if mode == "discovery":
        return "Discovery mix"
    if mode == "import":
        return "Imported"
    if mode == "tracks" or creator:
        name = " ".join((agent or "").split())[:40]
        by = f"Made by {name}" if name else "Made by your agent"
        return by if mode == "tracks" else f"Described · {by[0].lower()}{by[1:]}"
    return "Described"


def address(mode: str, ident: str) -> str:
    if mode == "discovery":
        return f"/playlists/{ident}"
    if mode == "import":
        return f"/playlists/import/{ident}"
    return f"/playlists/describe/{ident}"


def version(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def allowed(scopes: str) -> str:
    """A grant's permissions (JSON) as a short sentence: "Can make playlists, ..."."""
    try:
        granted = json.loads(scopes)
    except ValueError:
        granted = []
    words = [AGENT_CAN[s] for s in AGENT_CAN if isinstance(granted, list) and s in granted]
    return "Can " + ", ".join(words) if words else "No permissions"


def definition(form: dict[str, str]) -> Definition:
    seeds = []
    try:
        for row in csv.reader(form.get("seed_songs", "").splitlines(), delimiter="|", strict=True):
            if not row:
                continue
            if not 2 <= len(row) <= 4:
                raise PlaylistError("Enter each song on its own line as Artist | Song | Album.")
            seeds.append(dict(zip(("artist", "title", "album", "version"), row, strict=False)))
    except csv.Error as exc:
        raise PlaylistError("Check the song titles and their quotation marks.") from exc
    preset = form.get("preset", "")
    if preset and (preset not in PRESETS or form.get("new_from_artists") == "true"):
        raise PlaylistError("Choose a mix from Made for you.")
    defaults = preset_definition(preset) if preset else Definition()
    refresh = form.get("refresh", "manual")
    if refresh not in ("manual", "daily", "weekly"):
        raise PlaylistError("Choose when to refresh the mix.")
    spec = Definition.model_validate(
        {
            "name": form.get("name", ""),
            "count": form.get("count", "30"),
            "preset": preset,
            "unfamiliar_percent": form.get("unfamiliar_percent", str(defaults.unfamiliar_percent)),
            "new_from_artists": form.get("new_from_artists") == "true",
            "seed_songs": seeds,
            "seed_artists": [
                line.strip() for line in form.get("seed_artists", "").splitlines() if line.strip()
            ],
            "exclude_genres": [
                line.strip() for line in form.get("exclude_genres", "").splitlines() if line.strip()
            ],
            "max_per_artist": form.get("max_per_artist", str(defaults.max_per_artist)),
            "exclude_days": form.get("exclude_days", str(defaults.exclude_days)),
            "repeat_days": form.get("repeat_days", str(defaults.repeat_days)),
            "cadence": refresh,
            "brief": form.get("brief", "") if form.get("ai") == "true" else "",
            "ai": form.get("ai") == "true",
            # Direct publication needs the controls shown by this form. A page
            # promising a preview must keep that intent when submitted later.
            "review_before_publishing": form.get("publication_mode") != "direct"
            or form.get("review_before_publishing") == "true",
        }
    )
    if spec.new_from_artists and spec.count > RELEASE_LIMIT:
        raise PlaylistError(f"Choose up to {RELEASE_LIMIT} songs for New from your artists.")
    return spec


def history_setup(connection: Connection | None) -> str:
    """What the account's source of listening history still needs ("": nothing)."""
    if connection is None:
        return ""
    try:
        connection.require_history()
    except PlaylistError as exc:
        return str(exc)
    return ""


class Pages:
    def __init__(self, dashboard: Dashboard) -> None:
        self.dashboard = dashboard

    def routes(self) -> list[Route]:
        page = self.dashboard._personal_page
        return [
            Route("/playlists", page(self.index), methods=["GET", "POST"]),
            Route("/playlists/connection", page(self.connect), methods=["POST"]),
            Route("/playlists/ai-preferences", page(self.preferences), methods=["POST"]),
            Route("/playlists/host-ai", page(self.host_ai), methods=["POST"]),
            Route("/playlists/private-ai", page(self.private_ai), methods=["POST"]),
            Route("/playlists/forget", page(self.forget), methods=["POST"]),
            # Revoking an agent only takes access away: the session is enough (``agents``).
            Route("/playlists/agents", page(self.agents, verify=False), methods=["POST"]),
            *editions.Pages(self).routes(),
            *picker.Pages(self.dashboard).routes(),
            *RequestPages(self.dashboard).routes(),
            *ImportPages(self.dashboard).routes(),
            Route("/playlists/{mix}", page(self.detail), methods=["GET", "POST"]),
            Route("/playlists/{mix}/action", page(self.action), methods=["POST"]),
        ]

    @property
    def service(self) -> Playlists:
        services = self.dashboard.services
        if not services or not services.playlists:
            raise PlaylistError("Playlist services are starting.")
        return services.playlists

    @property
    def radio(self) -> bool:
        """Whether Shijhon answers radio and similar artists (from each source of similar songs)."""
        services = self.dashboard.services
        return bool(services and services.catalog and services.radio and services.radio.enabled)

    @property
    def listening(self) -> bool:
        """Whether ListenBrainz is asked too (it needs no key)."""
        services = self.dashboard.services
        listening = getattr(services, "listenbrainz", None)
        return bool(listening and listening.on)

    async def owned_connection(self, session: Session) -> Connection:
        """The account's saved sign-in, for this request only while its session is still
        signed in (``Dashboard.still_signed_in``)."""
        connection = await self.service.connection(
            session.user_id, guard=self.dashboard.still_signed_in(session)
        )
        if not session.user_id or connection.user_id != session.user_id:
            raise PlaylistError(
                "These playlist settings belong to a previous account."
                " Forget them before reconnecting."
            )
        return connection

    async def agent_access(self, session: Session) -> dict[str, Any]:
        """Agent access as the Playlists page shows it: whether it serves in this run, the
        address to add to an agent app, and the account's agents - connected, or signed out
        (no credential for the address in use: it changed, or they lapsed)."""
        service = self.service
        address, failed = self.dashboard.agent_access()
        grants = await service.requests.tokens(session.user_id)
        active = [grant for grant in grants if not grant["revoked"]]
        live: set[str] = set()
        if address and active:
            rows = await service.repo.store.fetchall(
                "SELECT DISTINCT grant_id FROM agent_oauth_tokens"
                " WHERE resource=? AND expires>? AND used=0",
                [address, time.time()],
            )
            live = {row["grant_id"] for row in rows}
        host = urlsplit(address).hostname
        return {
            "on": bool(address),
            "failed": failed,
            "address": address,
            "plain": address.startswith("http://") and host not in LOOPBACK_HOSTS,
            "agents": [
                {
                    "id": grant["id"],
                    "name": grant["name"],
                    "since": grant["created"],
                    "can": allowed(grant["scopes"]),
                    "signed_in": grant["id"] in live,
                }
                for grant in active
            ],
            "revoked": len(grants) - len(active),
        }

    async def failures(self, owner: str, offset: int, limit: int) -> list[dict[str, Any]]:
        service = self.service
        library = service.requests.library
        rows = await service.repo.store.fetchall(
            "SELECT n.id, m.id AS mix, a.error, m.definition, count(*) OVER () AS total,"
            " max(n.id) OVER () AS latest " + _FAILURES + " ORDER BY n.id DESC LIMIT ? OFFSET ?",
            [owner, library, library, limit, offset],
        )
        failures = []
        for row in rows:
            spec = Definition.model_validate_json(row["definition"])
            failures.append(
                {
                    "id": row["id"],
                    "name": spec.name,
                    "href": address(spec.mode, row["mix"]),
                    "error": row["error"],
                    "total": row["total"],
                    "latest": row["latest"],
                }
            )
        return failures

    async def dismiss_failures(self, owner: str, notice: int, *, through: bool) -> int:
        """A bulk dismissal stops at the last notice visible when the page loaded."""
        service = self.service
        library = service.requests.library
        async with service.repo.store.transaction() as db:
            cursor = await db.execute(
                "DELETE FROM playlist_failure_notices WHERE id IN (SELECT n.id "  # noqa: S608
                + _FAILURES
                + " AND n.id BETWEEN ? AND ?)",
                [owner, library, library, 1 if through else notice, notice],
            )
            return cursor.rowcount

    async def listing(
        self, owner: str, *, mixes: bool = False, home: bool = False, offset: int = 0
    ) -> list[dict[str, Any]]:
        """Show outstanding decisions before applying the page limit, even for old mixes."""
        service = self.service
        library = service.requests.library
        rows = await service.repo.store.fetchall(
            "SELECT m.id,m.definition,m.playlist_id,m.enabled,"
            " coalesce(r.creator,d.creator) AS creator,g.name AS agent,"
            " a.state,a.error, json_extract(a.data,'$.skipped') AS missing,"
            " json_extract(a.data,'$.short') AS short, json_extract(a.data,'$.minimum') AS minimum,"
            " json_array_length(a.data,'$.selected') AS found, m.due"
            " FROM playlist_mixes m"
            " LEFT JOIN playlist_runs a ON a.id=(SELECT id FROM playlist_runs"
            " WHERE mix=m.id ORDER BY created DESC LIMIT 1)"
            " LEFT JOIN playlist_requests r ON r.id=m.id"
            " LEFT JOIN playlist_imports i ON i.id=m.id"
            " LEFT JOIN playlist_discovery_requests d ON d.id=m.id"
            " LEFT JOIN playlist_agent_tokens g ON g.id=coalesce(r.creator,d.creator)"
            " WHERE m.owner=? AND (r.id IS NULL OR r.library=?)"
            " AND (i.id IS NULL OR i.library=?)"
            " AND (?=0 OR json_extract(m.definition,'$.mode')='discovery')"
            " ORDER BY CASE WHEN a.state='preview' THEN 0"
            " WHEN a.state='uncertain' OR (a.state='failed' AND NOT ?) THEN 1"
            " WHEN ? AND json_extract(m.definition,'$.mode')='discovery' THEN 2 ELSE 3 END,"
            " m.rowid DESC LIMIT ? OFFSET ?",
            [owner, library, library, mixes, home, home, LISTED + 1, offset],
        )
        shown = []
        for row in rows:
            spec = Definition.model_validate_json(row["definition"])
            state = row["state"] or ""
            missing = row["missing"] if spec.mode == "import" else 0
            shown.append(
                {
                    "id": row["id"],
                    "name": spec.name,
                    "href": address(spec.mode, row["id"]),
                    "made": made(spec.mode, row["creator"], row["agent"]),
                    "count": spec.count if spec.mode != "import" else 0,
                    "state": STATES.get(state, ""),
                    "new_music": spec.new_from_artists,
                    "mix": spec.mode == "discovery",
                    "preset": spec.preset,
                    "preview": state == "preview",
                    "short": bool(state == "preview" and row["short"]),
                    "found": row["found"],
                    "minimum": row["minimum"],
                    "previous": bool(row["playlist_id"]),
                    "due": row["due"],
                    "error": row["error"] if state == "postponed" else "",
                    "attention": state in ("preview", "failed", "uncertain"),
                    "failed": state == "failed",
                    "running": state in UNFINISHED,
                    "refreshes": CADENCES.get(spec.cadence, "") if row["enabled"] else "",
                    "missing": missing if isinstance(missing, int) and missing > 0 else 0,
                }
            )
        return shown

    async def agents(self, request: Request, session: Session) -> Response:
        """Revoke one of the account's agents (agents connect themselves). The signed-in
        session and its form token are the authority (the route is not verified with
        Navidrome, and this uses no playlist connection), so an agent can be revoked while
        Navidrome is down or the saved playlist password is stale. So every answer is a
        redirect to the (verified) page or a plain refusal: nothing personal is shown."""
        services = self.dashboard.services
        if not services or not services.playlists:
            return PlainTextResponse("Shijhon is starting.\n", 503, headers=HEADERS)
        service = services.playlists
        form = request.state.form
        if form.get("action") != "revoke":
            return PlainTextResponse(
                "Agents connect themselves at the MCP address.\n", 400, headers=HEADERS
            )
        async with service.changes:
            await service.repo.store.execute(
                "UPDATE playlist_agent_tokens SET revoked=? WHERE id=? AND owner=? AND revoked=0",
                [time.time(), form.get("agent", ""), session.user_id],
            )
        return self.dashboard._see("/playlists#agents")

    async def local_ai_row(self) -> dict[str, Any] | None:
        """The row of ``playlists.allow_private_api`` (a saved setting, as on the settings
        pages: the environment locks it), shown with server AI's API connection."""
        dashboard = self.dashboard
        if dashboard.saved is None:
            return None
        groups = sections.rows(
            "playlists",
            dashboard.host.configured,
            await dashboard.saved.all(),
            addon_names=[],
            date=day,
            locked=dashboard.host.locked,
        )
        return next(
            (row for _, rows in groups for row in rows if row["name"] in PLAYLIST_KEYS), None
        )

    async def render(
        self,
        session: Session,
        *,
        error: str = "",
        mix: dict[str, Any] | None = None,
        form: dict[str, str] | None = None,
        rules_form: dict[str, str] | None = None,
        discovery: str = "",
        prefill: dict[str, str] | None = None,
        offset: int = 0,
    ) -> Response:
        service = self.service
        connection = await service.repo.connection(session.user_id)
        if connection and connection.user_id != session.user_id:
            connection = None
            error = (
                error
                or "A previous account's playlist settings must be forgotten before reconnecting."
            )
        listed = (
            await self.listing(connection.user_id, mixes=bool(discovery), offset=offset)
            if connection and mix is None and discovery != "settings"
            else []
        )
        taste = getattr(service, "taste", None)
        owner = session.user_id
        prefs = await taste.steering.settings(owner) if taste and (mix or discovery) else Settings()
        tags = {}
        strengths = []
        pending_hides: set[str] = set()
        if taste and discovery == "settings":
            tags = {e.item_id: e for e in await taste.steering.entries(owner) if e.kind == "genre"}
            strengths = [(name, tags.get(fold(name))) for name, _ in await genres(taste, owner)]
        releases = getattr(service, "new_releases", None)
        follows = bool(releases and discovery == "mixes" and (await releases.status(owner)).enabled)
        runs = await service.repo.runs(mix["id"]) if mix else []
        edits = await remembered(service.repo.store, mix["id"]) if mix else None
        if mix and runs and taste:
            pending_hides = await taste.steering.hidden_tracks(
                owner, [Track.model_validate(t) for t in runs[0]["data"].get("selected", [])]
            )
        learning = (
            edits_view(
                runs[0]["data"].get("edits") if runs else None,
                edits,
            )
            if edits
            else None
        )
        chosen = connection or Connection.model_construct()
        fields: dict[str, Any] = {
            "history_user": connection.history_user if connection else "",
            "history_source": connection.history_source if connection else "navidrome",
            "listens_source": chosen.listens_source,
            "listenbrainz_user": chosen.listenbrainz_user,
            "similar_source": chosen.similar_source,
            "tags_source": chosen.tags_source,
            "backend": connection.backend if connection else "none",
            "model": connection.model if connection else "",
            "endpoint": connection.endpoint if connection else "",
        }
        shared = await service.repo.shared_ai()
        if session.is_admin and shared:
            fields.update({key: shared[key] for key in ("backend", "model", "endpoint")})
        if form is not None:
            # Preserve only non-secret choices after a refused save.
            fields.update({key: form[key] for key in fields if key in form})
        if not session.is_admin:
            # Even a formerly administrative profile's endpoint/model is host state.
            fields.update(backend="none", model="", endpoint="")
        choices = await service.ai_choices(session.user_id)
        spec = Definition.model_validate_json(mix["definition"]) if mix else Definition()
        rules_values = spec.model_dump()
        rules_values.update(
            preset=spec.preset,
            seed_songs=picker.songs_text(spec.seed_songs),
            seed_artists="\n".join(spec.seed_artists),
            exclude_genres="\n".join(spec.exclude_genres),
        )
        if prefill and mix is None:
            rules_values.update(prefill)
        pending_refresh = any(
            r["data"].get("enable_after")
            and r["state"] in ("queued", "generating", "preview", "publishing", "uncertain")
            for r in runs
        )
        rules_enabled = bool(mix and (mix["enabled"] or pending_refresh))
        if rules_form is not None:
            for key in rules_values:
                if key in rules_form:
                    rules_values[key] = rules_form[key]
            rules_values["new_from_artists"] = rules_form.get("new_from_artists") == "true"
            if rules_values["preset"] not in PRESETS:
                rules_values["preset"] = ""
            rules_values["ai"] = rules_form.get("ai") == "true"
            rules_values["review_before_publishing"] = (
                rules_form.get("publication_mode") != "direct"
                or rules_form.get("review_before_publishing") == "true"
            )
            rules_enabled = rules_form.get("refresh", "manual") != "manual"
            rules_values["cadence"] = rules_form.get("refresh", "manual")
        return await self.dashboard._render(
            "discovery.html" if discovery else "playlists.html",
            session=session,
            current="discovery" if discovery or mix else "playlists",
            discovery=discovery,
            prefs=prefs,
            preset_names=PRESETS,
            starters=starters(listed, prefs) if discovery == "mixes" else [],
            edition=await editions.current(service, mix) if mix else None,
            preview_edits=preview_edits.controls(runs[0] if runs else None),
            ready=bool(taste),
            tags=strengths,
            follows=follows,
            new_music_key=secrets.token_hex(16),
            notice=self.dashboard._flash_for(session, "settings")
            if discovery == "settings"
            else None,
            leaves=edits.ids if edits else set(),
            hidden=pending_hides,
            error=error,
            # A refused or missing saved sign-in: a new sign-in renews it.
            sign_in_again=error in SIGN_IN_MESSAGES,
            connected=bool(connection),
            **fields,
            # What the chosen source of listening history still needs, if anything.
            history_setup=history_setup(connection),
            # Last.fm refused the saved key (its account lacks Last.fm Pro).
            key_refused=bool(
                connection
                and connection.history_key.get_secret_value()
                and service.history.refusals.refused(connection.history_key)
            ),
            saved_history_source=(
                connection.history_source
                if connection and connection.history_key.get_secret_value()
                else ""
            ),
            # The key also answers radio and similar artists, while that is on.
            radio=self.radio,
            listening=self.listening,
            ai_mode=(
                "shared"
                if connection and connection.use_shared_ai
                else "keep"
                if connection and connection.backend != "none"
                else "none"
            ),
            shared_ai_available=bool(shared and shared.get("backend") != "none"),
            ai_choices=choices,
            private_ai=(
                {key: getattr(connection, key) for key in ("backend", "model", "endpoint")}
                if session.is_admin
                and connection
                and not connection.use_shared_ai
                and connection.backend != "none"
                else None
            ),
            allowed_models="\n".join(shared.get("allowed_models", [])) if session.is_admin else "",
            listed=listed[:LISTED],
            more=len(listed) > LISTED,
            previous=max(0, offset - LISTED) if offset else None,
            following=offset + LISTED if len(listed) > LISTED else None,
            describing=await service.describing(connection, is_admin=session.is_admin),
            new_mix_open=(bool(prefill) or rules_form is not None) and mix is None,
            mix=mix,
            learning=learning,
            definition=spec,
            rules_definition=rules_values,
            release_limit=RELEASE_LIMIT,
            rules_enabled=rules_enabled,
            request_key=(rules_form or {}).get("request_key") or secrets.token_hex(16),
            mix_version=version(mix["definition"]) if mix else "",
            runs=runs,
            pending_refresh=pending_refresh,
            agent=await self.agent_access(session) if mix is None and not discovery else None,
            local_ai=(
                await self.local_ai_row()
                if session.is_admin and mix is None and not discovery
                else None
            ),
            cli_enabled=service.settings.allow_cli,
            history_days=service.settings.history_days,
        )

    async def index(self, request: Request, session: Session) -> Response:
        if request.method != "POST":
            start = request.query_params.get("offset", "0")[:7]
            return await self.render(session, offset=int(start) if start.isdecimal() else 0)
        try:
            service = self.service
            connection = await self.owned_connection(session)
            async with service.changes:
                form = request.state.form
                start = form.get("start")
                card = start or (RELEASES if form.get("new_from_artists") == "true" else "")
                if card:
                    if card != RELEASES and card not in PRESETS:
                        raise PlaylistError("Choose a mix from Made for you.")
                    # Two tabs can show the same unstarted card. Only the first activates it.
                    existing = await service.repo.store.fetchone(
                        "SELECT id FROM playlist_mixes WHERE owner=? AND"
                        " ((? AND json_extract(definition,'$.new_from_artists')=1)"
                        " OR json_extract(definition,'$.preset')=?) ORDER BY rowid DESC LIMIT 1",
                        [session.user_id, card == RELEASES, card],
                    )
                    if existing:
                        return self.dashboard._see(f"/playlists/{existing['id']}")
                if start:
                    if start == RELEASES:
                        spec = await self.rules(
                            {
                                "new_from_artists": "true",
                                "publication_mode": "direct",
                                "name": "New from your artists",
                                "refresh": request.state.form.get("refresh", ""),
                            },
                            connection,
                        )
                    else:
                        connection.require_history()
                        if start in ("on_repeat", "rediscover", "hidden_gems") and service.taste:
                            prefs = await service.taste.steering.settings(session.user_id)
                            if prefs.stop_learning:
                                raise PlaylistError(
                                    "This mix needs listening history. Check Discovery settings."
                                )
                        spec = preset_definition(start)
                else:
                    spec = await self.rules(request.state.form, connection)
                ident = await service.repo.create_discovery(
                    connection.user_id,
                    request.state.form.get("request_key", ""),
                    spec,
                    enable_after=bool(start)
                    or request.state.form.get("refresh", "manual") != "manual",
                )
                service.notify()
            return self.dashboard._see(f"/playlists/{ident}")
        except (PlaylistError, ValidationError) as exc:
            error = (
                str(exc)
                if isinstance(exc, PlaylistError)
                else "Check the mix rules. A brief requires AI curation."
            )
            return await self.render(
                session,
                error=error,
                rules_form=None if request.state.form.get("start") else request.state.form,
                discovery="mixes" if request.state.form.get("origin") == "discovery" else "",
            )

    async def rules(self, form: dict[str, str], connection: Connection) -> Definition:
        if form.get("new_from_artists") == "true":
            releases = self.service.new_releases
            if (
                not releases
                or not self.service.taste
                or not (await releases.status(connection.user_id)).enabled
            ):
                raise PlaylistError("Turn on release checks on New releases first.")
            prefs = await self.service.taste.steering.settings(connection.user_id)
            cadence = "daily" if prefs.new_music == "rolling" else "weekly"
            if form.get("refresh", "manual") not in ("manual", cadence):
                raise PlaylistError("The release schedule changed. Reload the page.")
            form = {**form, "refresh": cadence}
        else:
            connection.require_history()
        return definition(form)

    async def history_key(
        self, form: dict[str, str], old: Connection, source: str, user: str
    ) -> SecretStr:
        """The Last.fm API key a save keeps, from the key source chosen (``source``) and the
        Last.fm username entered (``user``).

        - A key never moves from one source to the other: a switch to Navidrome's key reads
          it now, and a switch to an API key takes the one entered, or none.
        - Navidrome's key is read again at each save, so a key changed in Navidrome is used.
          When it can't be read, a switch to it or a new username is refused and the
          previous settings stay; otherwise the key saved from Navidrome earlier stays.
        - A blank username keeps the source's key, for the other sources that use it.
        """
        switched = source != old.history_source
        if source == "navidrome":
            try:
                return await self.service.client.history_key()
            except PlaylistError:
                if switched or user not in ("", old.history_user):
                    raise
                if user and not old.history_key.get_secret_value():
                    raise
                return old.history_key
        entered = form.get("history_key", "")
        if entered or switched:
            return SecretStr(entered)
        return old.history_key

    async def connect(self, request: Request, session: Session) -> Response:
        form = request.state.form
        service = self.service
        try:
            if not session.is_admin and (
                any(key in form for key in (*AI_FIELDS, "allowed_models")) or "share_ai" in form
            ):
                raise PlaylistError("Only administrators can configure server AI.")
            async with service.changes:
                # The authorization is the one the dashboard sign-in saved (every sign-in
                # renews it): this form never asks for the password.
                old = await self.owned_connection(session)
                owner_id, token, salt = (
                    old.user_id,
                    old.token.get_secret_value(),
                    old.salt.get_secret_value(),
                )
                history_source = form.get("history_source", old.history_source)
                history_user = form.get("history_user", old.history_user).strip()
                history_key = await self.history_key(form, old, history_source, history_user)
                sources = {
                    name: form.get(name, getattr(old, name))
                    for name in (
                        "listens_source",
                        "listenbrainz_user",
                        "similar_source",
                        "tags_source",
                    )
                }
                ai_mode = form.get("ai_mode", "keep")
                if ai_mode not in ("keep", "shared", "none"):
                    raise PlaylistError("Choose a saved AI service or no AI.")
                shared_ai = ai_mode == "shared" or (ai_mode == "keep" and old.use_shared_ai)
                if session.is_admin and "backend" in form:
                    shared_ai = False
                    backend = form["backend"]
                    endpoint = form.get("endpoint", "").strip() if backend == "api" else ""
                    model = form.get("model", "").strip() if backend != "none" else ""
                elif ai_mode == "keep":
                    backend, endpoint, model = old.backend, old.endpoint, old.model
                else:
                    backend, endpoint, model = "none", "", ""
                if backend == "api" and (not endpoint or not model):
                    raise PlaylistError("Enter an API base URL and model for the API connection.")
                connection = Connection(
                    user_id=owner_id,
                    username=session.username,
                    token=SecretStr(token),
                    salt=SecretStr(salt),
                    history_user=history_user,
                    history_key=history_key,
                    history_source=history_source,
                    **sources,
                    backend=backend,
                    endpoint=endpoint,
                    model=model,
                    use_shared_ai=shared_ai,
                    epoch=old.epoch,
                    api_key=SecretStr(
                        (form.get("api_key", "") if backend == "api" else "")
                        or (
                            old.api_key.get_secret_value()
                            if old.backend == backend == "api" and old.endpoint == endpoint
                            else ""
                        )
                    ),
                )
                lastfm = (
                    connection.listens_source,
                    connection.similar_source,
                    connection.tags_source,
                )
                if "lastfm" in lastfm and connection.lastfm_key is None:
                    raise PlaylistError("Enter a Last.fm API key, or choose another source.")
                if connection.listens_source == "lastfm" and not history_user:
                    raise PlaylistError("Enter your Last.fm username for its listening history.")
                if connection.listens_source == "listenbrainz" and not connection.listenbrainz_user:
                    raise PlaylistError("Enter your ListenBrainz username for its listens.")
                await service.save_connection(
                    connection,
                    # Saved only while this session is still signed in: a sign-in after a
                    # password change that ended it meanwhile stays as it saved itself.
                    also=self.dashboard.still_signed_in(session),
                    configure_host=form.get("share_ai") == "true",
                    allowed_models=(
                        [
                            line.strip()
                            for line in form["allowed_models"].splitlines()
                            if line.strip()
                        ]
                        if session.is_admin and "allowed_models" in form
                        else None
                    ),
                )
            # A key in use that is new, or that Last.fm refused, is asked about once: the
            # page then says so when Last.fm refuses it (``key_refused``).
            await service.history.recheck(connection)
            return self.dashboard._see(
                "/discovery/settings" if form.get("origin") == "discovery" else "/playlists"
            )
        except (PlaylistError, ValidationError) as exc:
            error = str(exc) if isinstance(exc, PlaylistError) else "Check the connection fields."
            return await self.render(
                session,
                error=error,
                form=form,
                discovery="settings" if form.get("origin") == "discovery" else "",
            )

    async def private_ai(self, request: Request, session: Session) -> Response:
        if not session.is_admin:
            return await self.render(session, error="Only administrators can configure server AI.")
        return await self.connect(request, session)

    async def host_ai(self, request: Request, session: Session) -> Response:
        form = request.state.form
        try:
            if not session.is_admin:
                raise PlaylistError("Only administrators can configure server AI.")
            # Only this setting of [playlists] is taken from a form (never a runner's command).
            # First, so that the connection saved with it may use a private address; given
            # back when the connection is refused, so that a refused form changes nothing. The
            # section's other saves wait meanwhile, so that giving it back undoes no other.
            local = {key: value for key, value in form.items() if key in PLAYLIST_KEYS}
            before: dict[str, str] = {}
            dashboard = self.dashboard
            async with contextlib.AsyncExitStack() as held:
                if local and dashboard.saved is not None:
                    await held.enter_async_context(dashboard._section_saves.hold("playlists"))
                    running = dashboard.running or dashboard.host.configured
                    before = {
                        key: "true" if getattr(running.playlists, key) else "false" for key in local
                    }
                    _, written, _ = await dashboard._save(
                        session, "playlists", local, whole=False, held=True
                    )
                    if written is None:
                        raise PlaylistError("The setting for AI on this network was not saved.")
                try:
                    async with self.service.changes:
                        old = await self.owned_connection(session)
                        shared = await self.service.repo.shared_ai()
                        backend = form.get("backend", "none")
                        endpoint = form.get("endpoint", "").strip() if backend == "api" else ""
                        model = form.get("model", "").strip() if backend != "none" else ""
                        if backend == "api" and (not endpoint or not model):
                            raise PlaylistError(
                                "Enter an API base URL and model for the API connection."
                            )
                        previous = shared or {
                            **old.model_dump(),
                            "api_key": old.api_key.get_secret_value(),
                        }
                        api_key = (
                            form.get("api_key", "")
                            or (
                                previous.get("api_key", "")
                                if previous.get("backend") == "api"
                                and previous.get("endpoint") == endpoint
                                else ""
                            )
                            if backend == "api"
                            else ""
                        )
                        configured = Connection.model_validate(
                            {
                                **old.model_dump(),
                                "backend": backend,
                                "endpoint": endpoint,
                                "model": model,
                                "api_key": api_key,
                                "use_shared_ai": False,
                            }
                        )
                        models = [
                            line.strip()
                            for line in form.get("allowed_models", "").splitlines()
                            if line.strip()
                        ]
                        await self.service.configure_shared_ai(configured, allowed_models=models)
                except (PlaylistError, ValidationError):
                    if before:
                        await dashboard._save(session, "playlists", before, whole=False, held=True)
                    raise
            return self.dashboard._see("/playlists")
        except (PlaylistError, ValidationError) as exc:
            message = str(exc) if isinstance(exc, PlaylistError) else "Check the host AI fields."
            return await self.render(session, error=message, form=form)

    async def preferences(self, request: Request, session: Session) -> Response:
        try:
            form = request.state.form
            if set(form) - {"csrf", "ai_mode", "preferred_model"}:
                raise PlaylistError("Personal AI preferences accept a service and approved model.")
            mode = form.get("ai_mode", "shared")
            if mode not in ("shared", "none"):
                raise PlaylistError("Choose server AI or no AI.")
            async with self.service.changes:
                await self.service.choose_ai_model(
                    session.user_id,
                    form.get("preferred_model", ""),
                    use_shared_ai=mode == "shared",
                    guard=self.dashboard.still_signed_in(session),
                )
            return self.dashboard._see("/playlists")
        except (PlaylistError, ValidationError) as exc:
            message = str(exc) if isinstance(exc, PlaylistError) else "Choose an approved model."
            return await self.render(session, error=message)

    async def forget(self, request: Request, session: Session) -> Response:
        service = self.service
        async with service.changes:
            await service.repo.disconnect(session.user_id, session.username)
        return self.dashboard._see("/playlists")

    async def detail(self, request: Request, session: Session) -> Response:
        mix: dict[str, Any] | None = None
        try:
            service = self.service
            connection = await service.repo.connection(session.user_id)
            if not connection:
                raise PlaylistError(NO_SAVED_SIGN_IN)
            if connection.user_id != session.user_id:
                raise PlaylistError("This mix is unavailable for this account.")
            if request.method != "POST":
                mix = await service.repo.mix(request.path_params["mix"], connection.user_id)
                if Definition.model_validate_json(mix["definition"]).mode != "discovery":
                    return self.dashboard._see(f"/playlists/describe/{mix['id']}")
                return await self.render(session, mix=mix)
            connection = await self.owned_connection(session)
            async with service.changes:
                mix = await service.repo.mix(request.path_params["mix"], connection.user_id)
                if Definition.model_validate_json(mix["definition"]).mode != "discovery":
                    mix = None
                    raise PlaylistError("Use this request's Describe a playlist page.")
                if request.method == "POST":
                    if request.state.form.get("version") != version(mix["definition"]):
                        raise PlaylistError("This mix changed. Reload the page before saving.")
                    active = await service.repo.runs(mix["id"])
                    preview_edits.protect(active)
                    if any(r["state"] in ("publishing", "uncertain") for r in active):
                        raise PlaylistError(
                            "Finish checking the current publication before changing the mix."
                        )
                    spec = await self.rules(request.state.form, connection)
                    if (
                        spec.new_from_artists
                        != Definition.model_validate_json(mix["definition"]).new_from_artists
                    ):
                        raise PlaylistError("Reload the mix before changing its rules.")
                    await service.repo.store.execute(
                        "UPDATE playlist_runs SET state='discarded' WHERE mix=?"
                        " AND state IN ('queued','generating','preview')",
                        [mix["id"]],
                    )
                    await service.repo.store.execute(
                        "UPDATE playlist_mixes SET definition=?,enabled=0 WHERE id=?",
                        [spec.model_dump_json(), mix["id"]],
                    )
                    await service.repo.enqueue(
                        mix["id"],
                        enable_after=request.state.form.get("refresh", "manual") != "manual",
                        actor="",  # (the owner's: ``Requests.guard``)
                    )
                    service.notify()
                    return self.dashboard._see(f"/playlists/{mix['id']}")
            return await self.render(session, mix=mix)
        except (PlaylistError, ValidationError) as exc:
            error = (
                str(exc)
                if isinstance(exc, PlaylistError)
                else "Check the mix rules. A brief requires AI curation."
            )
            return await self.render(
                session,
                error=error,
                mix=mix,
                rules_form=request.state.form if request.method == "POST" else None,
            )

    async def action(self, request: Request, session: Session) -> Response:
        service = self.service
        mix: dict[str, Any] | None = None
        try:
            connection = await self.owned_connection(session)
            if request.state.form.get("action") in ("remove", "replace", "undo_remove"):
                ident = request.path_params["mix"]
                current = await service.repo.mix(ident, connection.user_id)
                if Definition.model_validate_json(current["definition"]).mode != "discovery":
                    raise PlaylistError("Use this request's Describe a playlist page.")
                mix = current
                await preview_edits.edit(service, connection, ident, request.state.form)
                return self.dashboard._see(f"/playlists/{ident}")
            async with service.changes:
                mix = await service.repo.mix(request.path_params["mix"], connection.user_id)
                if Definition.model_validate_json(mix["definition"]).mode != "discovery":
                    mix = None
                    raise PlaylistError("Use this request's Describe a playlist page.")
                form = request.state.form
                action = form.get("action")
                if action in ("generate", "preview"):
                    await service.repo.enqueue(  # (the owner's: ``Requests.guard``)
                        mix["id"], review=True if action == "preview" else None, actor=""
                    )
                elif action in ("pause", "enable"):
                    if action == "enable" and (not mix["playlist_id"] or not mix["published"]):
                        raise PlaylistError("Publish the playlist before enabling refreshes.")
                    spec = Definition.model_validate_json(mix["definition"])
                    if action == "enable" and not spec.interval:
                        raise PlaylistError(
                            "Choose a daily or weekly cadence before enabling refreshes."
                        )
                    if action == "pause":
                        await service.repo.pause(mix["id"])
                    else:
                        await service.repo.store.execute(
                            "UPDATE playlist_mixes SET enabled=1,due=? WHERE id=?",
                            [time.time() + spec.interval, mix["id"]],
                        )
                elif action == "delete":
                    if form.get("version") != version(mix["definition"]):
                        raise PlaylistError("Reload the mix before deleting it.")
                    active = await service.repo.runs(mix["id"])
                    preview_edits.protect(active)
                    if any(r["state"] in (*UNFINISHED, "uncertain") for r in active):
                        raise PlaylistError("Finish the current run before deleting this mix.")
                    await service.repo.store.execute(
                        "DELETE FROM playlist_mixes WHERE owner=? AND id=?",
                        [session.user_id, mix["id"]],
                    )
                    return self.dashboard._see("/discovery")
                elif action == "forget_edits":
                    await forget(service.repo.store, mix["id"])
                else:
                    run = await service.repo.run(form.get("run", ""))
                    if run["mix"] != mix["id"]:
                        raise PlaylistError("That run does not belong to this mix.")
                    preview_edits.check_revision(run, form)
                    # The owner publishes or rechecks with their own authority, also a run
                    # of a mix an agent made or asked for (and was disconnected since).
                    run["data"]["actor"] = ""
                    if action in ("leave", "undo_leave", "hide_song", "hide_artist"):
                        await self.change_track(session.user_id, mix["id"], run, form)
                    elif (
                        action == "loosen"
                        and run["state"] == "preview"
                        and run["data"].get("loosen")
                    ):
                        await service.loosen(session.user_id, run["id"])
                    elif action == "publish" and run["state"] == "preview":
                        if run["data"].get("clear_inbox") and form.get("clear") != "yes":
                            raise PlaylistError("Confirm clearing this inbox before publishing.")
                        confirm_short(form, run["data"])
                        schedule = Definition.model_validate_json(mix["definition"]).cadence
                        refresh = form.get("refresh", "manual")
                        current_refresh = (
                            schedule
                            if mix["enabled"] or run["data"].get("enable_after")
                            else "manual"
                        )
                        if form.get("original_refresh", refresh) != current_refresh:
                            raise PlaylistError(
                                "The refresh schedule changed. Reload this preview."
                            )
                        if refresh not in ("manual", schedule):
                            raise PlaylistError("Choose when to refresh the mix.")
                        run["data"]["enable_after"] = refresh != "manual"
                        if not run["data"]["enable_after"]:
                            await service.repo.store.execute(
                                "UPDATE playlist_mixes SET enabled=0 WHERE id=?", [mix["id"]]
                            )
                        await service.repo.update(run["id"], "publishing", run["data"])
                    elif (
                        action == "recheck"
                        and run["state"] in ("failed", "uncertain")
                        and (run["data"].get("selected") or run["data"].get("clear_inbox"))
                    ):
                        if Definition.model_validate(
                            run["data"]["definition"]
                        ) != Definition.model_validate_json(mix["definition"]):
                            raise PlaylistError(
                                "This selection uses previous mix rules. Generate again."
                            )
                        active = await service.repo.runs(mix["id"])
                        if any(
                            r["id"] != run["id"]
                            and r["state"]
                            in ("queued", "generating", "preview", "publishing", "uncertain")
                            for r in active
                        ):
                            raise PlaylistError(
                                "Finish the current run before retrying an older selection."
                            )
                        await service.repo.update(run["id"], "publishing", run["data"])
                    elif action == "discard" and run["state"] == "preview":
                        await service.repo.update(run["id"], "discarded", run["data"])
                    else:
                        raise PlaylistError("That action is no longer available. Reload this page.")
                service.notify()
            return self.dashboard._see(f"/playlists/{mix['id']}")
        except PlaylistError as exc:
            return await self.render(session, error=str(exc), mix=mix)

    async def change_track(
        self, owner: str, mix: str, run: dict[str, Any], form: dict[str, str]
    ) -> None:
        """Use only the owner's saved selection for song identities and credits."""
        service = self.service
        data = run["data"]
        selected = data.get("selected", [])
        pos = form.get("position", "")
        if (
            run["state"] not in ("published", "preview")
            or not pos.isdecimal()
            or len(pos) > 3
            or int(pos) >= len(selected)
            or (await service.repo.runs(mix))[0]["id"] != run["id"]
        ):
            raise PlaylistError("Check the latest selection for this mix.")
        index = int(pos)
        track = Track.model_validate(selected[index])
        action = form["action"]
        if action == "leave":
            async with service.repo.store.transaction() as db:
                await keep(db, mix, "dashboard:" + run["id"], time.time(), [track], [])
        elif action == "undo_leave":
            await forget(service.repo.store, mix, [track.id])
        elif service.taste:
            native_ids = data.get("native_ids", [])
            native = native_ids[index] if index < len(native_ids) else ""
            if action == "hide_artist":
                artist = await lead_artist(service.taste, owner, track, native)
                if not artist:
                    raise PlaylistError("This song's artist could not be identified yet.")
                await service.taste.steering.steer(
                    owner, "hide", "artist", artist, source="dashboard", name=track.artist
                )
            else:
                await service.taste.steering.steer(
                    owner,
                    "hide",
                    "song",
                    track.id,
                    source="dashboard",
                    name=f"{track.title} · {track.artist}",
                )
        else:
            raise PlaylistError("Discovery is starting.")

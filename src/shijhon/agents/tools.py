"""Account-scoped music tools with explicit readiness and bounded personal reads."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import Any, Literal

import anyio
from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.routes import build_resource_metadata_url
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import AnyHttpUrl, Field, ValidationError

from shijhon.agents.admin import AdministratorRequired, AdminTools, register_admin_tools
from shijhon.agents.library import (
    ARTIST_RELEASES,
    CATALOG_SETUP,
    MAX_RELEASES,
    LibraryAdditions,
    LibraryTools,
    register_library_tools,
)
from shijhon.agents.oauth import OAuth
from shijhon.agents.playlists import IMPORT_TEXT, PlaylistTools, register_playlist_tools
from shijhon.agents.songs import (
    LIBRARY_KEYS,
    entry,
    sound_facts,
    spaced,
    summary,
    unique,
)
from shijhon.agents.taste import register_taste_tools, visible_reason
from shijhon.catalog.model import CatalogRelease
from shijhon.downloads import Preparation
from shijhon.downloads.model import (
    MAX_AGENT_REQUESTS,
    MAX_BATCHES,
    MAX_ENTRIES,
    ConnectionRequired,
    PreparationError,
)
from shijhon.matching.normalize import core_title, featured_names
from shijhon.new_releases import NewReleases, released
from shijhon.playlists.edits import forget
from shijhon.playlists.facts import Facts, tag_key
from shijhon.playlists.import_formats import MAX_ROWS
from shijhon.playlists.listenbrainz import ListeningUnavailable
from shijhon.playlists.model import (
    CatalogRateLimited,
    Connection,
    Model,
    PlaylistError,
    UpstreamUnavailable,
)
from shijhon.playlists.prompt import context
from shijhon.playlists.requests import (
    ADDITIONS,
    PlaylistRequest,
    RequestError,
    SetupRequired,
    TrackAddition,
    TrackChange,
)
from shijhon.playlists.resolve import native_track
from shijhon.playlists.similar import (
    LASTFM,
    LISTENBRAINZ,
    NAVIDROME,
    Similarity,
    SimilarUnavailable,
    song_key,
)
from shijhon.playlists.sound import SongSound, Sound, SoundUnavailable
from shijhon.taste.tuning import AGENT_BATCH_SIZE, AGENT_CHANGES_PER_DAY
from shijhon.views.entries import album_name
from shijhon.views.ids import album_id

log = logging.getLogger(__name__)

MAX_SONG_IDS = 100
MAX_SEEDS = 20
MAX_AVOID = 20
MAX_RESULTS = 100
MAX_STEPS = 30
MAX_STEERING = 10
PLAYLIST_SEEDS = 30
PROFILE_SONGS = 500
LOOKUPS = 8
SOUND_SECONDS = 10
FACTS_SECONDS = 5
STATUS_SECONDS = 3
TAG_SECONDS = 5  # the longest one call waits for new tags
TAG_MARGIN = 3  # what the call keeps for the rest of its work
TAG_LEAST = 1.0  # a shorter wait asks the source of tags for nothing
TAG_REQUESTS = 40  # requests for tags in one call; tags already known cost none
SOUND_TOOLS = ["find_similar_songs", "search_by_sound", "find_sound_path"]
LISTENING_SEEDS = 5  # seeds of one find_listened_together call
LISTENING_SONGS = 50  # similar songs asked of each source for one seed
LISTENING_SECONDS = 12  # the longest one call waits for the sources
LISTENING_RESERVE = 4  # of those, kept for Navidrome's own after ListenBrainz's turn
LASTFM_REFUSED = (
    "Last.fm refuses the saved key: it answers only keys whose account has Last.fm Pro. The"
    " user can choose a free source on the Playlists page."
)
LISTENBRAINZ_OFF = (
    "ListenBrainz is turned off on this server. A Navidrome administrator can turn it on on"
    " the ListenBrainz page of Shijhon's settings, or the user chooses another source on the"
    " Playlists page."
)
SOUND_SETUP = (
    "A Navidrome administrator can connect AudioMuse-AI on the Sound analysis page of Shijhon's"
    " settings."
)


class Choices(Model):
    model: str = Field(
        max_length=100,
        description="Your personal choice among administrator-approved models on the shared "
        "AI service. Blank uses the administrator's default. Does not change the host service "
        "or the external agent's model.",
    )


class SeedTrack(Model):
    artist: str = Field(min_length=1, max_length=300, description="The song's artist.")
    title: str = Field(min_length=1, max_length=300, description="The song's title.")


class PermissionRequired(RequestError):
    def __init__(self, scopes: list[str], requested: list[str]) -> None:
        super().__init__("Reconnect and grant: " + ", ".join(scopes) + ".", 403)
        self.scopes = scopes
        self.requested = requested


class Tools:
    def __init__(
        self,
        oauth: OAuth,
        preparation: Preparation | None = None,
        releases: NewReleases | None = None,
        *,
        adder: LibraryAdditions | None = None,
        host: Any = None,
    ) -> None:
        self.oauth, self.service = oauth, oauth.service
        self.preparation = preparation
        self.releases = releases  # new releases of the artists accounts follow
        self.adding = LibraryTools(self, adder)  # catalog releases added to the library
        self.admin = AdminTools(self, host)  # the Library page's albums, the server's status
        self.setup_url = oauth.base + "/shijhon/playlists"
        self.sound_url = oauth.base + "/shijhon/sound"
        self.releases_url = oauth.base + "/shijhon/new-releases"
        self.managed = PlaylistTools(self)

    async def auth(self, *scopes: str, discovery: bool = False) -> AccessToken:
        current = get_access_token()
        token = await self.oauth.verify_token(current.token) if current else None
        if not token:
            raise RequestError("Reconnect this agent to Shijhon.", 401)
        if not set(scopes) <= set(token.scopes):
            raise PermissionRequired(
                [scope for scope in scopes if scope not in token.scopes],
                list(dict.fromkeys([*token.scopes, *scopes])),
            )
        if discovery and not (token.claims or {}).get("discovery_consent"):
            # The token predates the expanded status/history descriptions. Refreshing
            # it is insufficient; show the current consent screen first.
            raise PermissionRequired(
                [s for s in scopes if s in ("history", "status")], list(token.scopes)
            )
        return token

    @staticmethod
    def grant(token: AccessToken) -> str:
        return str((token.claims or {})["grant_id"])

    async def guarded(self, operation: Callable[[], Awaitable[dict[str, Any]]]) -> CallToolResult:
        meta = None
        try:
            with anyio.fail_after(20):
                data = {"ok": True, **await operation()}
            failed = False
        except (PlaylistError, PreparationError, ValidationError, TimeoutError) as exc:
            status = (
                exc.status
                if isinstance(exc, RequestError)
                else 503
                if isinstance(exc, UpstreamUnavailable)
                else 400
            )
            data = {
                "ok": False,
                "error": {
                    "code": {
                        401: "authentication_required",
                        403: "permission_required",
                        404: "not_found",
                        409: "conflict",
                        424: "setup_required",
                        503: "temporarily_unavailable",
                    }.get(status, "request_unavailable"),
                    "message": str(exc)
                    if isinstance(exc, (PlaylistError, PreparationError))
                    else "Check the input or try again later.",
                    "setup_url": self.setup_url,
                },
            }
            if isinstance(exc, SetupRequired):
                data["error"]["missing_configuration"] = [exc.feature]
                if exc.feature == "audio_preparation":
                    data["error"]["setup_url"] = self.oauth.base + "/shijhon/downloads"
                if exc.feature == "sound_analysis":
                    data["error"]["setup_url"] = self.sound_url
            if isinstance(exc, CatalogRateLimited):
                data["error"]["code"] = "rate_limited"
            if isinstance(exc, AdministratorRequired):
                # No permission is missing: connecting again would not help.
                data["error"]["code"] = "administrator_required"
            if isinstance(exc, PermissionRequired):
                data["error"]["missing_permissions"] = exc.scopes
                metadata = build_resource_metadata_url(AnyHttpUrl(self.oauth.resource))
                scope = " ".join(exc.requested)
                meta = {
                    "mcp/www_authenticate": [
                        f'Bearer error="insufficient_scope", resource_metadata="{metadata}",'
                        f' scope="{scope}"',
                    ]
                }
            failed = True
        except SoundUnavailable:
            data = {
                "ok": False,
                "error": {
                    "code": "temporarily_unavailable",
                    "message": "Sound analysis is temporarily unavailable. Try again later, or "
                    "choose songs from your own musical knowledge.",
                    "feature": "sound_analysis",
                },
            }
            failed = True
        except Exception:
            data = {
                "ok": False,
                "error": {
                    "code": "temporarily_unavailable",
                    "message": "Request unavailable. Check its status before retrying.",
                },
            }
            failed = True
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(data, ensure_ascii=False))],
            structured_content=data,
            is_error=failed,
            _meta=meta,
        )

    def sources(self, connection: Connection) -> dict[str, dict[str, Any]]:
        """The account's sources of listening history, similar songs and tags: the one it
        chose, the one in use (``none`` when it cannot answer; for similar songs, a key
        Last.fm refuses or ListenBrainz turned off gives way to ListenBrainz or Navidrome's
        own, as for radio) and what is missing for the choice."""
        history = self.service.history
        key = connection.lastfm_key
        refused = key is not None and history.refusals.refused(key)
        listening = Similarity(history).listening is not None

        def lastfm(needs_user: bool) -> list[str]:
            if key is None or (needs_user and not connection.history_user):
                return ["Connect a Last.fm username and API key on the Playlists page."]
            return [LASTFM_REFUSED] if refused else []

        listens = connection.listens_source
        listens_missing = {
            "shijhon": [],
            "navidrome": [],
            "lastfm": lastfm(True),
            "listenbrainz": [LISTENBRAINZ_OFF]
            if not listening
            else []
            if connection.listenbrainz_user
            else ["Enter a ListenBrainz username on the Playlists page."],
        }[listens]
        similar = connection.similar_source
        similar_missing = {
            "navidrome": [],
            "lastfm": lastfm(False),
            "listenbrainz": [] if listening else [LISTENBRAINZ_OFF],
        }[similar]
        in_use: str = similar
        asked: list[str]
        if similar == "lastfm" and not similar_missing:
            asked = [LASTFM, LISTENBRAINZ] if listening else [LASTFM]
        elif similar == "navidrome" or not listening:
            in_use, asked = NAVIDROME, [NAVIDROME]
        else:
            in_use, asked = LISTENBRAINZ, [LISTENBRAINZ, NAVIDROME]
        if in_use != similar:
            # Answered by another source meanwhile, as radio and discovery mixes are; the
            # reason is said by ``refused`` or the ListenBrainz outcome ``off``.
            similar_missing = []
        tags = connection.tags_source
        tags_missing = {
            "none": [],
            "lastfm": lastfm(False),
            "musicbrainz": [] if listening else [LISTENBRAINZ_OFF],
        }[tags]
        return {
            "listening_history": {
                "chosen": listens,
                "in_use": "none" if listens_missing else listens,
                "missing": listens_missing,
            },
            "similar_songs": {
                "chosen": similar,
                "in_use": in_use,
                "missing": similar_missing,
                "asked": asked,
                "refused": refused,
            },
            "tags": {
                "chosen": tags,
                "in_use": "none" if tags_missing else tags,
                "missing": tags_missing,
            },
        }

    async def capabilities(self) -> dict[str, Any]:
        token = await self.auth()
        connection = await self.service.connection(str(token.subject))
        choices = await self.service.ai_choices(connection.user_id)
        ai_missing: list[str] = []
        try:
            await self.service.ai_connection(connection, wait=False)
        except PlaylistError as exc:
            ai_missing = [str(exc)]
        sources = self.sources(connection)
        history_missing = sources["listening_history"]["missing"]
        audio_missing = [] if self.preparation else ["Audio services are starting."]
        adding = await self.service.daily_standing(connection.user_id)
        if self.preparation:
            saved = await self.preparation.repo.owner(str(token.subject))
            if saved and (
                not saved["authorization"]
                or saved["library_id"] != self.service.client.native.library_id
            ):
                audio_missing = ["Reconnect your Navidrome account on the Downloads page."]

        sound_missing, sound_reachable, sound_songs = [SOUND_SETUP], False, 0
        if self.service.sound is not None:
            try:
                with anyio.fail_after(STATUS_SECONDS):
                    status = await self.service.sound.status()
                if status.configured:
                    sound_missing = []
                    sound_reachable, sound_songs = status.reachable, status.songs
            except Exception:  # a hint source never fails the capabilities answer
                sound_missing = []  # connected; only its answer failed

        def feature(scopes: tuple[str, ...], missing: list[str]) -> dict[str, Any]:
            permissions = [scope for scope in scopes if scope not in token.scopes]
            return {
                "configured": not missing,
                "permitted": not permissions,
                "ready": not missing and not permissions,
                "missing_configuration": missing,
                "missing_permissions": permissions,
            }

        sound_feature = feature(("library",), sound_missing)
        sound_feature["ready"] = sound_feature["ready"] and sound_reachable
        releases = self.releases
        releases_on = (
            releases is not None
            and releases.available
            and (await releases.status(connection.user_id)).enabled
        )
        releases_missing = (
            ["A Navidrome administrator chooses a catalog on the Catalog page."]
            if releases is None or not releases.available
            else []
            if releases_on
            else ["The user turns on following their artists on the New releases page."]
        )
        adder = self.adding.adder
        adding_missing = (
            []
            if adder is not None and self.service.catalog is not None and adder.recorder
            else [CATALOG_SETUP]
        )
        # Asked of Navidrome now, and only for a connection that holds the permission.
        administrator = "admin" in token.scopes and await self.oauth.administrator(
            connection.user_id
        )
        administration = feature(("admin",), [])
        administration["ready"] = administration["ready"] and administrator
        taste = self.service.taste
        preferences = await self.service.preferences(connection.user_id)
        taste_missing = [] if taste else ["Discovery is starting."]
        renewed = bool((token.claims or {}).get("discovery_consent"))

        def discovery(scope: str) -> dict[str, Any]:
            result = feature((scope,), taste_missing)
            if not renewed:
                result.update(
                    permitted=False, ready=False, missing_permissions=[scope], reconnect=True
                )
            return result

        return {
            "permissions": token.scopes,
            "done_percent": {
                "agent": preferences.agent_percent,
                "described": preferences.prompt_percent,
                "discovery": preferences.mix_percent,
            },
            "features": {
                "taste": {
                    **discovery("history"),
                    "tools": ["get_taste", "get_suggestions"],
                },
                "playlist_feedback": {
                    **discovery("status"),
                    "tools": ["get_playlist_feedback"],
                },
                "steer": {**feature(("steer",), taste_missing), "tools": ["steer"]},
                "ratings": feature(("ratings",), taste_missing),
                "library": feature(("library",), []),
                "library_additions": {
                    **feature(("add",), adding_missing),
                    "tools": ["search_catalog", "add_to_library", "get_library_addition"],
                },
                "server_administration": {
                    **administration,
                    # (Not asked, and so not said, for a connection without the permission.)
                    **({"administrator": administrator} if "admin" in token.scopes else {}),
                    "tools": [
                        "get_album_completion",
                        "change_album_completion",
                        "get_server_status",
                    ],
                },
                "native_playlists": feature(("library",), []),
                "song_facts": {
                    **feature(("library",), []),
                    "tools": ["get_song_facts", "get_playlist_profile"],
                    "tags": not sources["tags"]["missing"] and connection.tags_source != "none",
                    "tags_source": connection.tags_source,
                },
                "sound_analysis": {
                    **sound_feature,
                    "reachable": sound_reachable,
                    "analyzed_songs": sound_songs,
                    "tools": SOUND_TOOLS,
                    "setup_url": self.sound_url,
                },
                "listening_similarity": {
                    **feature(("library",), sources["similar_songs"]["missing"]),
                    "tools": ["find_listened_together"],
                    "sources": {
                        name: name in sources["similar_songs"]["asked"]
                        for name in (LASTFM, LISTENBRAINZ, NAVIDROME)
                    },
                },
                "listening_history": feature(("history",), history_missing),
                "new_releases": {
                    **feature(("library", "history"), releases_missing),
                    "tools": ["get_new_releases"],
                    "setup_url": self.releases_url,
                },
                "agent_curated_playlist": {
                    **feature(("create",), []),
                    "tools": [
                        "create_playlist",
                        "replace_playlist_tracks",
                        "add_playlist_tracks",
                        "edit_playlist_tracks",
                    ],
                },
                "playlist_management": {
                    **feature(("create",), []),
                    "tools": [
                        "review_playlist_preview",
                        "retry_playlist_request",
                        "manage_playlist_refresh",
                    ],
                },
                "request_status": {
                    **feature(("status",), []),
                    "tools": ["list_playlist_requests", "get_playlist_request"],
                },
                "discovery_mix": {
                    **feature(("create", "history"), history_missing),
                    "tools": ["create_discovery_mix", "update_discovery_mix"],
                },
                "playlist_import": {
                    **feature(("create", "library"), []),
                    "tools": ["import_playlist", "get_playlist_import", "review_playlist_import"],
                },
                "description_playlist": feature(("create",), ai_missing),
                "recurring_description_playlist": feature(("create",), ai_missing),
                "connection_choices": feature(
                    ("settings",),
                    []
                    if choices["available"] and connection.use_shared_ai
                    else ["Select server AI in Playlists."],
                ),
                "audio_preparation": {
                    **feature(("downloads",), audio_missing),
                    "setup_url": self.oauth.base + "/shijhon/downloads",
                },
                "audio_preparation_status": feature(
                    ("status",), [] if self.preparation else ["Audio services are starting."]
                ),
            },
            # Where this account's listening history, similar songs and tags come from (its
            # choices on the Playlists page) and whether each answers.
            "sources": {
                name: {
                    "chosen": state["chosen"],
                    "in_use": state["in_use"],
                    "missing_configuration": state["missing"],
                }
                for name, state in sources.items()
            }
            | {
                "lastfm_key_refused": sources["similar_songs"]["refused"],
                "setup_url": self.setup_url,
            },
            "server_ai": {
                "configured": not ai_missing,
                "health": "not_checked",
                "personal_model": choices["model"],
                "default_model": choices["default_model"],
                "allowed_models": choices["allowed_models"],
            },
            "recurrence": {
                "executor": "shijhon",
                "cadences": ["daily", "weekly"],
                "described_playlists_need": "server_ai",
                "discovery_mixes_need": "listening_history",
                "agent_curated_playlists": "not scheduled: refresh them with "
                "replace_playlist_tracks when the user asks",
            },
            "setup": {
                "url": self.setup_url,
                "agent_configurable": [
                    "your model choice among administrator-approved server AI models",
                ],
                "browser_required": [
                    "Following your artists for new releases (New releases page)",
                    "AI connection credentials and endpoint",
                    "Sources of listening history, similar songs and tags, and a Last.fm key",
                    "AudioMuse-AI connection (Navidrome administrators, Sound analysis page)",
                ],
                "installation_required": [
                    "install and authenticate a server CLI runner",
                    "enable private API access",
                ],
            },
            "limits": {
                "steering_changes_per_day": AGENT_CHANGES_PER_DAY,
                "steering_changes_per_call": AGENT_BATCH_SIZE,
                "playlist_tracks": 100,
                "playlist_additions": ADDITIONS,
                "import_entries": getattr(self.service.settings, "import_max_entries", MAX_ROWS),
                "import_line_characters": IMPORT_TEXT,
                "read_page": 100,
                "song_facts_songs": MAX_SONG_IDS,
                "sound_seed_songs": MAX_SEEDS,
                "sound_avoid_songs": MAX_AVOID,
                "sound_results": MAX_RESULTS,
                "sound_path_steps": MAX_STEPS,
                "audio_preparation_entries": self.audio_entries,
                "audio_preparation_jobs": MAX_BATCHES,
                "audio_preparation_keys": MAX_AGENT_REQUESTS,
                "library_addition_releases": MAX_RELEASES,
                "library_addition_artist_releases": ARTIST_RELEASES,
                # Only while an administrator has set a daily cap on adding for this account.
                **({"added_releases_per_day": adding} if adding else {}),
            },
            "notes": [
                "Agent curation is the main path: you choose the songs and Shijhon resolves "
                "and publishes them; replace_playlist_tracks refreshes them later. Server AI "
                "is optional, for described playlists and their unattended refreshes.",
                "The user's playlists made on the dashboard or by other agents are listed and "
                "managed too. Telling library songs apart in them needs library permission.",
                "Read permissions do not imply consent to use personal context for every task.",
                "Library membership is not listening evidence. Entries can include placeholders.",
                "Song facts, tags and sound analysis are approximate hints and many "
                "songs have none. Your own musical knowledge comes first; a missing fact is "
                "never a reason to drop a song.",
                "Explicit tracks stay in order. Check done_percent, minimum and short. "
                "Short selections wait for review. require_all publishes all or none.",
                *(
                    [
                        "This account may add a limited number of catalog releases to the "
                        "library within 24 hours (limits.added_releases_per_day). Songs "
                        "whose releases are over the limit are left out of a playlist with "
                        "that reason; songs already in the library are never limited."
                    ]
                    if adding
                    else []
                ),
                "add_to_library adds whole catalog albums to the user's library, only on "
                "their request and with the add permission; an artist is bounded "
                "(limits.library_addition_artist_releases unless the call says otherwise).",
                "The Library page's albums and the server's status are for Navidrome "
                "administrators with the admin permission, checked at every call.",
                "Configured AI has not been tested by a model call. Failures report an error.",
                "OAuth authorizes music access, without delegating the agent's AI subscription.",
            ],
        }

    @property
    def audio_entries(self) -> int:
        """The longest playlist an audio preparation takes (the playlist import limit)."""
        return self.preparation.max_entries if self.preparation else MAX_ENTRIES

    def audio(self) -> Preparation:
        if self.preparation is None:
            raise SetupRequired("audio_preparation", "Audio services are starting.")
        return self.preparation

    async def prepare_audio(self, playlist_id: str, key: str) -> dict[str, Any]:
        token = await self.auth("downloads")
        owner, creator = str(token.subject), self.grant(token)
        connection = await self.service.connection(owner)

        async def check() -> None:
            fresh = await self.auth("downloads")
            if str(fresh.subject) != owner or self.grant(fresh) != creator:
                raise RequestError("Reconnect this agent to Shijhon.", 401)

        service = self.audio()
        try:
            ident = await service.prepare(
                owner,
                connection.username,
                playlist_id,
                creator=creator,
                idempotency_key=key,
                authorize=check,
            )
        except ConnectionRequired as exc:
            raise SetupRequired("audio_preparation", str(exc)) from None
        result = await service.repo.agent_status(owner, creator, ident)
        await check()
        return {"batch": result}

    async def audio_status(self, ident: str, offset: int, limit: int) -> dict[str, Any]:
        token = await self.auth("status")
        entries = self.audio_entries
        if not ident or len(ident) > 100 or not 0 <= offset <= entries or not 1 <= limit <= 100:
            raise RequestError(f"Use a batch ID, an offset up to {entries} and 1 to 100 songs.")
        result = await self.audio().repo.agent_status(
            str(token.subject), self.grant(token), ident, offset, limit
        )
        await self.auth("status")
        return {"batch": result}

    async def audio_list(self, offset: int, limit: int) -> dict[str, Any]:
        token = await self.auth("status")
        if not 0 <= offset <= 1000 or not 1 <= limit <= 100:
            raise RequestError("Use an offset up to 1000 and 1 to 100 batches.")
        rows = await self.audio().repo.store.fetchall(
            "SELECT id,playlist_id,title,state,error,created FROM audio_batches"
            " WHERE owner=? AND creator=? ORDER BY created DESC,id LIMIT ? OFFSET ?",
            [str(token.subject), self.grant(token), limit + 1, offset],
        )
        await self.auth("status")
        return {
            "batches": [dict(row) for row in rows[:limit]],
            "offset": offset,
            "has_more": len(rows) > limit,
            "location": "server",
        }

    async def audio_manage(self, ident: str, action: str) -> dict[str, Any]:
        token = await self.auth("downloads")
        if not ident or len(ident) > 100 or action not in ("retry", "resume", "cancel"):
            raise RequestError("Use a batch ID and retry, resume or cancel.")
        owner, creator = str(token.subject), self.grant(token)
        connection = await self.service.connection(owner)

        async def check() -> None:
            await self.auth("downloads")

        service = self.audio()
        try:
            await service.action(
                owner, connection.username, ident, action, creator=creator, authorize=check
            )
        except ConnectionRequired as exc:
            raise SetupRequired("audio_preparation", str(exc)) from None
        result = await service.repo.agent_status(owner, creator, ident)
        await check()
        return {"batch": result}

    def sound_source(self) -> Sound:
        if self.service.sound is None:
            raise SetupRequired(
                "sound_analysis",
                f"Sound analysis is not set up. {SOUND_SETUP} Meanwhile choose songs from your "
                "own musical knowledge.",
            )
        return self.service.sound

    @staticmethod
    async def bounded[T](work: Awaitable[T]) -> T:
        """One call to the analyzer, which may be slow or away; never past its deadline."""
        try:
            with anyio.fail_after(SOUND_SECONDS):
                return await work
        except TimeoutError:
            raise SoundUnavailable("The analyzer did not answer in time.") from None

    async def facts(self, ids: list[str]) -> tuple[dict[str, SongSound], str]:
        """Sound facts as hints: a missing or failing analyzer only means there are none."""
        sound = self.service.sound
        if sound is None:
            return {}, "not_configured"
        if not ids:
            return {}, "ok"
        try:
            with anyio.fail_after(FACTS_SECONDS):
                found = await sound.facts(ids)
        except Exception:
            return {}, "unavailable"
        wanted = set(ids)
        return {key: value for key, value in found.items() if key in wanted}, "ok"

    async def add_sound(self, entries: list[dict[str, Any]]) -> str:
        """Put each entry's sound facts on it, if it has some; the state of the analyzer."""
        sounds, state = await self.facts([e["id"] for e in entries if "id" in e])
        for item in entries:
            if item.get("id") in sounds:
                item["sound"] = sound_facts(sounds[item["id"]])
        return state

    @staticmethod
    def tag_wait() -> float:
        """Seconds a call can still give the source of tags: its own limit, less what the
        call's deadline needs for the rest of its work."""
        left = anyio.current_effective_deadline() - anyio.current_time()
        return max(0.0, min(TAG_SECONDS, left - TAG_MARGIN))

    async def add_tags(
        self,
        facts: Facts,
        songs: Iterable[Mapping[str, Any]],
        entries: Sequence[dict[str, Any]],
        *,
        fetch: bool,
    ) -> str:
        """Put each entry's tags on it and say how that went: ``not_configured`` (no source
        of tags can be asked: none chosen, no Last.fm key, ListenBrainz off), ``cached_only``
        (nothing was asked for), ``ok``, ``partial`` (time or the request limit ran out
        first: ask again for more) or ``unavailable``. Tags known from earlier are used
        first; a missing, slow or failing source never fails the call."""
        off = facts.tag_status == "off"  # (the tags already cached are still put on)
        tracks = []
        for raw in songs:
            try:
                tracks.append(native_track(dict(raw)))
            except (ValueError, TypeError, KeyError):
                continue  # no artist or title to look up
        wait = self.tag_wait() if fetch and not off else 0.0
        facts.requests = TAG_REQUESTS
        try:
            await facts.lookup_tags(tracks, cached_only=wait < TAG_LEAST, budget=wait)
        except Exception as exc:  # a hint source: the tool still answers
            log.warning("agent tags unavailable: %s", type(exc).__name__)
            return "unavailable"
        for item in entries:
            if tags := facts.song_tags.get(str(item.get("id"))):
                item["tags"] = tags
        if off:
            return "not_configured"
        if facts.tag_status != "used":
            return "unavailable"
        if not fetch:
            return "cached_only"
        unasked = any(tag_key(t.artist, t.title) not in facts.tags for t in tracks)
        return "partial" if unasked else "ok"

    async def cached_tags(
        self,
        connection: Connection,
        songs: Iterable[Mapping[str, Any]],
        entries: list[dict[str, Any]],
    ) -> dict[str, str]:
        """Tags already known, on list entries: nothing is asked of the source, so lists stay
        fast. ``{"tags": "cached_only"}`` when a source that can be asked makes that worth
        saying."""
        state = await self.add_tags(Facts(self.service, connection), songs, entries, fetch=False)
        return {} if state == "not_configured" else {"tags": state}

    @staticmethod
    def song_ids(values: list[str], most: int, name: str) -> list[str]:
        if len(values) > most or not all(
            isinstance(v, str) and 0 < len(v) <= 100 and v.isprintable() for v in values
        ):
            raise RequestError(
                f"Use up to {most} Navidrome song IDs in {name}, "
                "each a printable string of at most 100 characters."
            )
        return unique(values)

    async def read_songs(
        self, connection: Connection, ids: list[str]
    ) -> tuple[dict[str, dict[str, Any]], list[str]]:
        """Songs as this account's library shows them, and the IDs it cannot read."""
        found: dict[str, dict[str, Any]] = {}
        limiter = anyio.CapacityLimiter(LOOKUPS)

        async def one(ident: str) -> None:
            async with limiter:
                try:
                    reply = await self.service.client.call(connection, "getSong", [("id", ident)])
                except PlaylistError:
                    return
            song = reply.get("song")
            if isinstance(song, dict) and song.get("id") == ident:
                found[ident] = song

        async with anyio.create_task_group() as group:
            for ident in ids:
                group.start_soon(one, ident)
        if ids and not found:
            # Unknown IDs are not an outage: if Navidrome itself is away, say so.
            await self.service.client.call(connection, "ping")
        return found, [ident for ident in ids if ident not in found]

    async def owned_playlist(self, connection: Connection, playlist_id: str) -> dict[str, Any]:
        if not playlist_id or len(playlist_id) > 200:
            raise RequestError("Use a native playlist ID.")
        playlist = await self.service.client.playlist(connection, playlist_id)
        if playlist.get("owner") != connection.username:
            raise RequestError("This playlist belongs to another owner.", 404)
        return playlist

    async def with_sound(self, entries: list[dict[str, Any]]) -> dict[str, Any]:
        state = await self.add_sound(entries)
        return {
            "sound_analysis": state,
            "songs_without_sound_facts": sum(1 for item in entries if "sound" not in item),
        }

    async def library(
        self, query: str, offset: int, limit: int, include_sound: bool = False
    ) -> dict[str, Any]:
        token = await self.auth("library")
        connection = await self.service.connection(str(token.subject))
        if len(query) > 300 or not 0 <= offset <= 100_000 or not 1 <= limit <= 100:
            raise RequestError(
                "Use a query up to 300 characters, a bounded offset and 1 to 100 results."
            )
        reply = await self.service.client.call(
            connection,
            "search3",
            [
                ("query", query),
                ("songCount", str(limit)),
                ("songOffset", str(offset)),
                ("artistCount", "0"),
                ("albumCount", "0"),
                ("musicFolderId", self.service.requests.library),
            ],
        )
        songs = reply.get("searchResult3", {}).get("song", [])[:limit]
        entries = [entry(song, LIBRARY_KEYS) for song in songs]
        extra = await self.with_sound(entries) if include_sound else {}
        extra.update(await self.cached_tags(connection, songs, entries))
        await self.auth("library")
        return {
            "tracks": entries,
            "offset": offset,
            "limit": limit,
            "has_more": len(songs) == limit,
            **extra,
        }

    async def history(self, limit: int) -> dict[str, Any]:
        token = await self.auth("history")
        if not 1 <= limit <= 100:
            raise RequestError("Read 1 to 100 history entries at a time.")
        connection = await self.service.connection(str(token.subject))
        try:
            connection.require_history()
        except PlaylistError as exc:
            raise SetupRequired("listening_history", str(exc)) from None

        async def check() -> None:
            await self.auth("history")
            if not connection.same_settings(await self.service.repo.connection(str(token.subject))):
                raise RequestError(
                    "The history connection changed. Read its current settings again."
                )

        data = await context(
            self.service,
            connection,
            history=True,
            library=False,
            limit=limit,
            history_days=self.service.settings.history_days,
            authorize=check,
        )
        source = data.pop("history_source", connection.listens_source)
        return {
            **{k: v for k, v in data.items() if k not in ("history_format", "history_complete")},
            # Navidrome's plays: songs last played within the window, each with its plays over
            # all time; the others: the listens within the window, one by one.
            "source": {
                "shijhon": "shijhon_plays",
                "navidrome": "navidrome_plays",
                "listenbrainz": "listenbrainz_listens",
                "lastfm": "lastfm_listens",
            }[source],
            "window_days": self.service.settings.history_days,
            "format": data.get("history_format", "recording_listen_counts"),
            "complete": data.get("history_complete", True),
        }

    async def new_releases(self, limit: int) -> dict[str, Any]:
        """The account's new releases as its apps' newest list starts with them. They come
        from its favorites and its plays: both permissions, as for reading either."""
        token = await self.auth("library", "history")
        if not 1 <= limit <= 100:
            raise RequestError("Read 1 to 100 new releases at a time.")
        connection = await self.service.connection(str(token.subject))
        service = self.releases
        if service is None or not service.available:
            return {
                "enabled": False,
                "releases": [],
                "message": "New releases need a catalog, which a Navidrome administrator "
                "chooses on the Catalog page.",
            }
        status = await service.status(connection.user_id)
        if not status.enabled:
            return {
                "enabled": False,
                "releases": [],
                "setup_url": self.releases_url,
                "message": "The user has not turned on following their artists. Only they "
                "can, on the New releases page of the dashboard.",
            }
        listed = await service.listed(connection.user_id, connection.username)
        ranking = await service.ranking(connection.user_id)
        token = await self.auth("library", "history")

        def item(release: CatalogRelease) -> dict[str, Any]:
            day = released(release.release_date)
            ranked = ranking.get(str(release.ref))
            return {
                "album_id": album_id(release.ref),
                "title": album_name(release),
                "artist": release.artist,
                "type": release.kind.value,
                "release_date": day.isoformat() if day is not None else "",
                "tracks": release.track_count or len(release.tracks),
                "score": round(ranked.score, 2) if ranked is not None else 0.0,
                "role": ranked.role if ranked is not None else "unclear",
                "reason": visible_reason(ranked.reason, "ratings" in token.scopes)
                if ranked
                else "",
            }

        return {
            "enabled": True,
            "releases": [item(release) for release in listed[:limit]],
            "total": len(listed),
            "has_more": len(listed) > limit,
            "window_days": service.days,
            "artists_followed": status.artists,
            "last_checked": (
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(status.checked_at))
                if status.checked_at is not None
                else None
            ),
            "last_check": {
                "": "finished",
                "sign_in": "not_run: the user signs in on the dashboard again",
                "unavailable": "not_finished: tried again within the hour",
            }[status.state]
            if status.checked_at is not None or status.state
            else "first check pending",
            "source": "the artists the user plays, favorites and keeps albums of most, "
            "checked daily against the catalog; releases not in their library, best first",
        }

    async def playlists(
        self, playlist_id: str, offset: int, limit: int, include_sound: bool = False
    ) -> dict[str, Any]:
        token = await self.auth("library")
        if not 0 <= offset <= 100_000 or not 1 <= limit <= 100:
            raise RequestError("Use a bounded offset and 1 to 100 results.")
        connection = await self.service.connection(str(token.subject))
        if playlist_id:
            playlist = await self.owned_playlist(connection, playlist_id)
            tracks = playlist.get("entry", [])[offset : offset + limit]
            entries = [entry(song) for song in tracks]
            result = {
                "playlist": {
                    key: playlist[key]
                    for key in ("id", "name", "songCount", "duration")
                    if key in playlist
                },
                "tracks": entries,
                "offset": offset,
                "has_more": offset + limit < len(playlist.get("entry", [])),
                **(await self.with_sound(entries) if include_sound else {}),
                **await self.cached_tags(connection, tracks, entries),
            }
        else:
            reply = await self.service.client.call(connection, "getPlaylists")
            playlists = [
                p
                for p in reply.get("playlists", {}).get("playlist", [])
                if p.get("owner") == connection.username
            ]
            result = {
                "playlists": [
                    {key: p[key] for key in ("id", "name", "songCount", "duration") if key in p}
                    for p in playlists[offset : offset + limit]
                ],
                "offset": offset,
                "has_more": offset + limit < len(playlists),
            }
        await self.auth("library")
        return result

    async def song_facts(self, song_ids: list[str]) -> dict[str, Any]:
        token = await self.auth("library")
        ids = self.song_ids(song_ids, MAX_SONG_IDS, "song_ids")
        if not ids:
            raise RequestError("Give at least one song ID.")
        connection = await self.service.connection(str(token.subject))
        found, missing = await self.read_songs(connection, ids)
        readable = [found[ident] for ident in ids if ident in found]
        entries = [entry(song) for song in readable]
        state = await self.add_sound(entries)
        tags = await self.add_tags(Facts(self.service, connection), readable, entries, fetch=True)
        await self.auth("library")
        return {
            "songs": entries,
            "unreadable_song_ids": missing,
            "without_sound_facts": [item["id"] for item in entries if "sound" not in item],
            "sound_analysis": state,
            "tags": tags,
        }

    async def playlist_profile(self, playlist_id: str, limit: int) -> dict[str, Any]:
        token = await self.auth("library")
        if not 1 <= limit <= 100:
            raise RequestError("List 1 to 100 songs.")
        connection = await self.service.connection(str(token.subject))
        playlist = await self.owned_playlist(connection, playlist_id)
        everything = [song for song in playlist.get("entry", []) if isinstance(song, dict)]
        entries = [entry(song) for song in everything[:PROFILE_SONGS]]
        sounds, state = await self.facts([item["id"] for item in entries if "id" in item])
        listed = entries[:limit]
        for item in listed:
            if item.get("id") in sounds:
                item["sound"] = sound_facts(sounds[item["id"]])
        # The listed songs get their tags looked up; the rest of the summary uses the ones
        # already known, so a long playlist does not wait for the source of tags.
        facts = Facts(self.service, connection)
        tags = await self.add_tags(facts, everything[: len(listed)], listed, fetch=True)
        await self.add_tags(
            facts, everything[len(listed) : len(entries)], entries[len(listed) :], fetch=False
        )
        await self.auth("library")
        return {
            "playlist": {
                key: playlist[key]
                for key in ("id", "name", "songCount", "duration")
                if key in playlist
            },
            "summary": {**summary(entries, sounds), "playlist_songs": len(everything)},
            "sound_analysis": state,
            "tags": tags,
            "songs": listed,
        }

    async def sound_songs(
        self, connection: Connection, ids: list[str], limit: int
    ) -> dict[str, Any]:
        """Songs an analyzer suggested, as this account sees them with their sound facts."""
        ids = unique(ids)[:limit]
        found, missing = await self.read_songs(connection, ids)
        readable = [found[ident] for ident in ids if ident in found]
        entries = [entry(song) for song in readable]
        state = await self.add_sound(entries)
        tags = await self.add_tags(Facts(self.service, connection), readable, entries, fetch=True)
        return {
            "songs": entries,
            "unreadable_song_ids": missing,
            "sound_analysis": state,
            "tags": tags,
        }

    async def similar(
        self, seeds: list[str], playlist_id: str, avoid: list[str], count: int
    ) -> dict[str, Any]:
        token = await self.auth("library")
        seed_ids = self.song_ids(seeds, MAX_SEEDS, "seed_song_ids")
        avoid_ids = self.song_ids(avoid, MAX_AVOID, "avoid_song_ids")
        if not 1 <= count <= MAX_RESULTS:
            raise RequestError(f"Ask for 1 to {MAX_RESULTS} songs.")
        if not seed_ids and not playlist_id:
            raise RequestError("Give seed_song_ids, a playlist_id, or both.")
        if set(seed_ids) & set(avoid_ids):
            raise RequestError("A song cannot be both a seed and one to avoid.")
        sound = self.sound_source()
        connection = await self.service.connection(str(token.subject))
        members: list[str] = []
        if playlist_id:
            playlist = await self.owned_playlist(connection, playlist_id)
            members = unique(
                str(song["id"])
                for song in playlist.get("entry", [])
                if isinstance(song, dict) and song.get("id")
            )
            if not members:
                raise RequestError("This playlist has no songs to use as seeds.")
        readable, unreadable = await self.read_songs(connection, seed_ids)
        if seed_ids and not readable and not members:
            raise RequestError("None of the seed songs could be read.", 404)
        sampled = spaced(members, PLAYLIST_SEEDS)
        used = unique([*readable, *sampled])
        # A reference playlist is the starting point: its own songs are not news.
        skip = {*members, *avoid_ids, *used}
        ids = await self.bounded(
            sound.similar(used, avoid=avoid_ids, count=min(count + len(members), MAX_RESULTS))
        )
        result = await self.sound_songs(
            connection, [ident for ident in unique(ids) if ident not in skip], count
        )
        await self.auth("library")
        return {
            "seeds": [entry(song) for song in readable.values()],
            "playlist_seed_songs": len(sampled),
            "unreadable_seed_ids": unreadable,
            **result,
        }

    async def by_sound(
        self, text: str, more: list[str], less: list[str], count: int
    ) -> dict[str, Any]:
        token = await self.auth("library")
        if not text.strip() or len(text) > 300:
            raise RequestError("Describe the sound in 1 to 300 characters.")
        if (
            len(more) > MAX_STEERING
            or len(less) > MAX_STEERING
            or not all(v.strip() and len(v) <= 100 for v in [*more, *less])
        ):
            raise RequestError(
                f"Use up to {MAX_STEERING} short phrases (1 to 100 characters) in each of "
                "more and less."
            )
        if not 1 <= count <= MAX_RESULTS:
            raise RequestError(f"Ask for 1 to {MAX_RESULTS} songs.")
        sound = self.sound_source()
        connection = await self.service.connection(str(token.subject))
        ids = await self.bounded(sound.search(text.strip(), more=more, less=less, count=count))
        result = await self.sound_songs(connection, ids, count)
        await self.auth("library")
        return result

    async def sound_path(self, start: str, end: str, steps: int) -> dict[str, Any]:
        token = await self.auth("library")
        ends = self.song_ids([start, end], 2, "start_song_id and end_song_id")
        if len(ends) != 2:
            raise RequestError("Choose two different songs.")
        if not 2 <= steps <= MAX_STEPS:
            raise RequestError(f"Use 2 to {MAX_STEPS} steps.")
        sound = self.sound_source()
        connection = await self.service.connection(str(token.subject))
        _, unreadable = await self.read_songs(connection, ends)
        if unreadable:
            raise RequestError("The start or end song could not be read.", 404)
        ids = await self.bounded(sound.path(start, end, steps=steps))
        result = await self.sound_songs(connection, ids, steps)
        await self.auth("library")
        return result

    async def listened_together(
        self, seed_ids: list[str], seed_tracks: list[SeedTrack], count: int
    ) -> dict[str, Any]:
        """Songs people listen to together with the seeds, from the account's source of
        similar songs: Last.fm (with the user's key) and ListenBrainz, ListenBrainz (with
        Navidrome's own for the seeds it knows none for), or Navidrome's own. Each source's
        lists, the songs on several lists and high on them first. Names only: whether the
        library or the catalog has a song is not looked up."""
        token = await self.auth("library")
        ids = self.song_ids(seed_ids, LISTENING_SEEDS, "seed_song_ids")
        if not 1 <= count <= MAX_RESULTS:
            raise RequestError(f"Ask for 1 to {MAX_RESULTS} songs.")
        if not ids and not seed_tracks:
            raise RequestError("Give seed_song_ids, seed_tracks, or both.")
        if len(ids) + len(seed_tracks) > LISTENING_SEEDS:
            raise RequestError(f"Use up to {LISTENING_SEEDS} seeds in all.")
        connection = await self.service.connection(str(token.subject))
        state = self.sources(connection)["similar_songs"]
        asked: list[str] = state["asked"]
        key = connection.lastfm_key if LASTFM in asked else None
        similarity = Similarity(self.service.history)
        readable, unreadable = await self.read_songs(connection, ids)
        named: dict[tuple[str, str], str] = {}  # (artist, title) -> library ID, when known
        for ident, read in readable.items():
            named.setdefault((str(read.get("artist") or ""), str(read.get("title") or "")), ident)
        for track in seed_tracks:
            named.setdefault((track.artist.strip(), track.title.strip()), "")
        seeds = [(artist, title) for artist, title in named if artist and title]
        if not seeds:
            raise RequestError("None of the seed songs could be read.", 404)
        sources = (LASTFM, LISTENBRAINZ, NAVIDROME)
        heard: dict[str, dict[int, list[tuple[str, str]]]] = {name: {} for name in sources}
        failed: dict[str, int] = dict.fromkeys(sources, 0)
        listened = anyio.Event()

        async def ask(source: str, at: int) -> None:
            """One source's songs for one seed, kept as soon as they are there."""
            artist, title = seeds[at]
            credits = dict.fromkeys((artist, (featured_names(artist) or [artist])[0].strip()))
            titles = dict.fromkeys((title, core_title(title) or title))
            names = [(c, t) for c in credits for t in titles if c and t]
            try:
                if source == LASTFM:
                    assert key is not None
                    heard[source][at] = await similarity.lastfm_tracks(key, names, LISTENING_SONGS)
                elif source == LISTENBRAINZ:
                    assert similarity.listening is not None
                    found = await similarity.listening.similar_songs(names, LISTENING_SONGS)
                    if found:
                        heard[source][at] = [(a, t) for a, t, _ in found]
                else:
                    theirs = await self.service.history.own().similar(
                        connection, artist, title, LISTENING_SONGS, named[seeds[at]]
                    )
                    heard[source][at] = [(s["artist"], s["title"]) for s in theirs]
            except (SimilarUnavailable, ListeningUnavailable, PlaylistError):
                failed[source] += 1
            except Exception as exc:  # one source never fails the other's answer
                log.warning("agent listening similarity failed: %s", type(exc).__name__)
                failed[source] += 1

        cut: set[str] = set()  # sources stopped before every seed was answered

        async def from_listenbrainz() -> None:
            # A slow ListenBrainz leaves Navidrome's own a turn for the seeds it lacks.
            share = LISTENING_SECONDS - (LISTENING_RESERVE if NAVIDROME in asked else 0)
            try:
                with anyio.move_on_after(share) as turn:
                    async with anyio.create_task_group() as group:
                        for at in range(len(seeds)):
                            group.start_soon(ask, LISTENBRAINZ, at)
                if turn.cancel_called:
                    cut.add(LISTENBRAINZ)
            finally:
                listened.set()

        async def from_navidrome() -> None:
            if LISTENBRAINZ in asked:  # (only for the seeds ListenBrainz knows none for)
                await listened.wait()
            async with anyio.create_task_group() as group:
                for at in range(len(seeds)):
                    if at not in heard[LISTENBRAINZ]:
                        group.start_soon(ask, NAVIDROME, at)

        with anyio.move_on_after(LISTENING_SECONDS) as waiting:
            async with anyio.create_task_group() as group:
                if LASTFM in asked:
                    for at in range(len(seeds)):
                        group.start_soon(ask, LASTFM, at)
                if LISTENBRAINZ in asked:
                    group.start_soon(from_listenbrainz)
                if NAVIDROME in asked:
                    group.start_soon(from_navidrome)
        scores: dict[tuple[str, str], float] = {}
        shown: dict[tuple[str, str], tuple[str, str]] = {}
        found_in: dict[tuple[str, str], set[str]] = {}
        own = {song_key(seed) for seed in seeds}
        for source in sources:
            for at in sorted(heard[source]):
                listed = heard[source][at]
                for rank, song in enumerate(listed):
                    if (song_id := song_key(song)) in own:
                        continue
                    scores[song_id] = scores.get(song_id, 0.0) + 1 - rank / len(listed)
                    shown.setdefault(song_id, song)
                    found_in.setdefault(song_id, set()).add(source)
        ranked = sorted(scores, key=lambda k: -scores[k])[:count]

        def outcome(source: str, off: str) -> str:
            """``ok``, ``partial`` (some seeds failed or ran out of time), ``unavailable``
            (none answered), ``not_needed`` (Navidrome's own, when ListenBrainz knew every
            seed), or ``off``/``not_configured``/``refused``/``not_chosen``."""
            if source not in asked:
                return off
            answered = len(heard[source])
            if source == NAVIDROME and LISTENBRAINZ in asked:
                wanted = len(seeds) - len(heard[LISTENBRAINZ])
                if not wanted:
                    return "not_needed"  # (ListenBrainz knew every seed)
            else:
                wanted = len(seeds)
            if answered >= wanted:
                return "ok"
            gave_up = failed[source] > 0 or waiting.cancel_called or source in cut
            if not gave_up:
                return "ok"
            return "partial" if answered else "unavailable"

        listening_off = "off" if similarity.listening is None else "not_chosen"
        await self.auth("library")
        return {
            "seeds": [{"artist": a, "title": t} for a, t in seeds],
            "unreadable_seed_ids": unreadable,
            "songs": [
                {
                    "artist": shown[k][0],
                    "title": shown[k][1],
                    "sources": sorted(found_in[k]),
                }
                for k in ranked
            ],
            "sources": {
                LISTENBRAINZ: outcome(LISTENBRAINZ, listening_off),
                LASTFM: outcome(
                    LASTFM,
                    "refused"
                    if state["refused"] and connection.similar_source == LASTFM
                    else "not_configured"
                    if connection.similar_source == LASTFM
                    else "not_chosen",
                ),
                NAVIDROME: outcome(NAVIDROME, "not_chosen"),
            },
        }

    async def create(self, request: PlaylistRequest, idempotency_key: str) -> dict[str, Any]:
        token = await self.auth(
            "create",
            *(("history",) if request.use_history or request.picks else ()),
            # Chosen references are library reads, like the library context.
            *(
                ("library",)
                if request.use_library or request.reference_playlists or request.reference_songs
                else ()
            ),
            discovery=request.picks,
        )
        async with self.service.changing():
            ident, created = await self.service.requests.create(
                str(token.subject),
                idempotency_key,
                request,
                creator=self.grant(token),
                scopes=token.scopes,
            )
        answer = await self.managed.answer(ident)
        settings = await self.service.preferences(str(token.subject))
        share = (
            100
            if request.require_all
            else (settings.agent_percent if request.tracks else settings.prompt_percent)
        )
        percent = answer.get("done_percent", share)
        target = answer.get("target_count", answer["count"])
        minimum = answer.get("minimum", (target * percent + 99) // 100)
        return {
            "created": created,
            "request": answer,
            "done_percent": percent,
            "minimum": minimum,
            "counts_as_done": answer["state"] == "published" and len(answer["selected"]) >= minimum,
        }

    async def request(
        self, ident: str, action: str = "status", songs: list[str] | None = None
    ) -> dict[str, Any]:
        """Any of the owner's Shijhon playlists, whatever made it: read with status
        permission, changed with create permission (and history for a discovery mix, or
        the context its saved instructions use). A retry or a refresh is this agent's own
        work, authorized by its grant. ``songs``: forget_edits forgets only these."""
        if songs is not None and (
            action != "forget_edits"
            or not 1 <= len(songs) <= 200
            or not all(isinstance(s, str) and 0 < len(s) <= 100 for s in songs)
        ):
            raise RequestError("Send 1 to 200 song IDs, with forget_edits only.")
        token = await self.auth("status" if action == "status" else "create")
        if not ident or len(ident) > 100:
            raise RequestError("Use a playlist request ID.")
        if action == "status":  # a read: it does not wait for a publication to finish
            return {"request": await self.managed.view(token, ident)}
        async with self.service.changing():
            token = await self.auth("create")
            owner, grant = str(token.subject), self.grant(token)
            await self.service.connection(owner)
            mix, definition = await self.managed.changes.mix(owner, ident)
            discovery = definition.mode == "discovery"
            if definition.mode == "import":
                raise RequestError("Act on an import with review_playlist_import.")
            if definition.mode == "tracks" and action in ("resume", "refresh", "preview"):
                raise RequestError(
                    "An agent-curated playlist has no server refresh: replace its tracks with "
                    "replace_playlist_tracks when the user asks."
                )
            if action not in ("pause", "forget_edits"):
                await self.auth(
                    "create",
                    *(("history",) if definition.use_history or discovery else ()),
                    *(("library",) if definition.use_library else ()),
                )
                if discovery:
                    await self.managed.changes.discovery(
                        owner, releases=definition.new_from_artists
                    )
                if action == "resume":
                    # Scheduled refreshes run with the authority the playlist was made with.
                    try:
                        await self.service.requests.guard(mix)
                    except RequestError as exc:
                        if exc.status != 401:
                            raise
                        raise RequestError(
                            "The agent that made this playlist was disconnected, so its "
                            "scheduled refreshes cannot run. Refresh it once with refresh, or "
                            "replace its tracks with replace_playlist_tracks.",
                            409,
                        ) from None
                elif action != "retry":
                    await self.service.requests.guard(mix, {"actor": grant})
            if action == "retry":
                await self.service.requests.rerun(owner, ident, actor=grant)
            elif action == "forget_edits":
                # Like a pause: it reads nothing and calls no model.
                forgotten = await forget(self.service.repo.store, ident, songs)
                return {"request": await self.managed.view(token, ident), "forgotten": forgotten}
            elif action == "pause":
                await self.service.repo.pause(ident)
            else:  # resume, refresh or preview: Shijhon's own selection
                if definition.ai:
                    self.service.requests.usable_ai(await self.service.connection(owner))
                if not discovery and not definition.save_instructions:
                    raise RequestError("This playlist has no saved refresh instructions.")
                if action == "resume":
                    if not definition.interval or not mix["published"]:
                        raise RequestError(
                            "Publish a playlist with daily or weekly refreshes first."
                        )
                    await self.service.repo.store.execute(
                        "UPDATE playlist_mixes SET enabled=1,due=? WHERE id=?",
                        [time.time() + definition.interval, ident],
                    )
                else:
                    try:
                        await self.service.repo.enqueue(
                            ident, review=True if action == "preview" else None, actor=grant
                        )
                    except PlaylistError as exc:
                        raise RequestError(str(exc), 409) from None
            self.service.notify()
        return {"request": await self.managed.answer(ident)}

    async def add(self, ident: str, tracks: TrackAddition, idempotency_key: str) -> dict[str, Any]:
        token = await self.auth("create")
        if not ident or len(ident) > 100:
            raise RequestError("Use a playlist request ID.")
        async with self.service.changing():
            token = await self.auth("create")
            # The agent's own grant authorizes the addition, also on another's request.
            added = await self.service.requests.add_tracks(
                str(token.subject), ident, idempotency_key, tracks, actor=self.grant(token)
            )
        return {"added": added, "request": await self.managed.answer(ident)}

    async def listing(self, limit: int, offset: int, kind: str) -> dict[str, Any]:
        token = await self.auth("status")
        return await self.managed.listing(token, limit, offset, kind)

    async def configure(self, choices: Choices) -> dict[str, Any]:
        token = await self.auth("settings")
        async with self.service.changing():
            await self.auth("settings")
            await self.service.choose_ai_model(str(token.subject), choices.model)
        # As a save on the dashboard: Last.fm is asked whether it accepts the key in use.
        await self.service.history.recheck(await self.service.connection(str(token.subject)))
        return {"updated": ["model"], "capabilities": await self.capabilities()}


def register_tools(
    mcp: MCPServer,
    oauth: OAuth,
    preparation: Preparation | None = None,
    releases: NewReleases | None = None,
    *,
    adder: LibraryAdditions | None = None,
    host: Any = None,
) -> Tools:
    """Register the tools; returns what they share (kept by the app for its lifetime)."""
    tools = Tools(oauth, preparation, releases, adder=adder, host=host)
    read = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
    write = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True)

    @mcp.tool(annotations=read)
    async def get_capabilities() -> CallToolResult:
        """Report configured features, granted permissions, limits and exact setup steps, including
        whether sound analysis answers. Does not read personal music or call a model.
        """
        return await tools.guarded(tools.capabilities)

    @mcp.tool(annotations=read)
    async def search_library(
        query: str = "", offset: int = 0, limit: int = 30, include_sound: bool = False
    ) -> CallToolResult:
        """Search or browse this user's library. Use only when the user requests library
        data/context. Library entries may include placeholders; membership is not
        listening evidence. Entries show year, genres and, when the files have them, bpm
        and moods, and community tags the server already knows (none are looked up here; use
        get_song_facts for that). include_sound adds approximate sound-analysis hints (tempo,
        key, energy and feature percentiles within this library, labels) to the songs that
        have them; many songs have none, and that says nothing against a song.
        """
        return await tools.guarded(lambda: tools.library(query, offset, limit, include_sound))

    @mcp.tool(annotations=read)
    async def get_listening_history(limit: int = 30) -> CallToolResult:
        """Read bounded recording/listen-count metadata from the connected history source. Requires
        the user's request to use history; library data cannot substitute for it.
        """
        return await tools.guarded(lambda: tools.history(limit))

    @mcp.tool(annotations=read)
    async def get_new_releases(limit: int = 30) -> CallToolResult:
        """New releases of the artists the user follows (those they play, favorite and keep
        albums of most): albums, singles and EPs from the last weeks that are not in their
        library, best first. Each has a score (how much the artist means to the user, times
        the artist's role - lead, first, co or featured - and how new it is), its role and a
        one-line reason. Their music apps' newest albums start with the strongest. Requires
        library and history permission and the user's request to use them. Says when the
        user has not turned following on (only they can, on the dashboard); the list is
        from Shijhon's daily check and may be empty.
        """
        return await tools.guarded(lambda: tools.new_releases(limit))

    @mcp.tool(annotations=read)
    async def get_native_playlists(
        playlist_id: str = "", offset: int = 0, limit: int = 30, include_sound: bool = False
    ) -> CallToolResult:
        """List the user's native playlists, or read one owned playlist's ordered tracks with
        year, genres and (when the files have them) bpm and moods, plus community tags the
        server already knows. include_sound adds approximate sound-analysis hints to the
        songs that have them. No server AI is
        needed. To relate a new request to a playlist, pass its ID as a reference to
        create_playlist; get_playlist_profile summarizes what it sounds like.
        """
        return await tools.guarded(
            lambda: tools.playlists(playlist_id, offset, limit, include_sound)
        )

    @mcp.tool(annotations=read)
    async def get_song_facts(song_ids: list[str]) -> CallToolResult:
        """Facts about up to 100 library songs by Navidrome song ID (from search_library or
        get_native_playlists): year, genres, bpm and moods when present, up to five community
        tags (from the user's chosen source, MusicBrainz or Last.fm; looked up within a few
        seconds, so a long list may be partly tagged and a second call adds more), and
        approximate sound-analysis hints (tempo, key, energy and feature percentiles within
        this library, labels) for the songs that have them. Songs without sound facts are
        listed; most libraries have many. Facts are hints, never a reason to reject a song:
        your own knowledge of the music comes first. Works without tags or sound analysis,
        with fewer facts.
        """
        return await tools.guarded(lambda: tools.song_facts(song_ids))

    @mcp.tool(annotations=read)
    async def get_playlist_profile(playlist_id: str, limit: int = 30) -> CallToolResult:
        """Describe one owned native playlist: its first songs (1 to 100, default 30) with facts,
        and a summary over up to 500 songs: year range, top genres, medians and spreads of
        energy, tempo and feature percentiles (percentiles compare songs within this library),
        top sound labels and community tags, and how many songs have sound facts or tags. Use
        it to see what an existing
        playlist is like, for example before building something more energetic. Hints only;
        works without sound analysis, with less in the summary.
        """
        return await tools.guarded(lambda: tools.playlist_profile(playlist_id, limit))

    @mcp.tool(annotations=read)
    async def find_similar_songs(
        seed_song_ids: list[str] | None = None,
        playlist_id: str = "",
        avoid_song_ids: list[str] | None = None,
        count: int = 30,
    ) -> CallToolResult:
        """Find library songs that sound like seed songs (up to 20 Navidrome song IDs) and/or an
        owned playlist, and unlike up to 20 songs to avoid. Returns up to 100 songs, best
        first, each with artist, title, album, sound facts and community tags when known; seeds
        and the playlist's own songs are left out. Needs sound analysis; says so when it is
        not set up or not reachable. Suggestions are hints: judge them with your own
        knowledge of the music and submit exact artist/title tracks to create_playlist.
        """
        return await tools.guarded(
            lambda: tools.similar(seed_song_ids or [], playlist_id, avoid_song_ids or [], count)
        )

    @mcp.tool(annotations=read)
    async def search_by_sound(
        text: str,
        more: list[str] | None = None,
        less: list[str] | None = None,
        count: int = 30,
    ) -> CallToolResult:
        """Find library songs from an English description of their sound (for example "slow
        dreamy piano"), steered with up to 10 short phrases each to push toward (more) and away
        from (less), such as more ["energetic"], less ["acoustic"]. Returns up to 100 songs,
        best first, each with artist, title, album and sound facts. Needs sound analysis;
        says so when it is not set up or not reachable. Results are hints, not a filter.
        """
        return await tools.guarded(lambda: tools.by_sound(text, more or [], less or [], count))

    @mcp.tool(annotations=read)
    async def find_sound_path(
        start_song_id: str, end_song_id: str, steps: int = 12
    ) -> CallToolResult:
        """Find library songs that move gradually in sound from one Navidrome song to another
        (2 to 30 songs, both ends included), for example to order or bridge a playlist. Each has
        artist, title, album and sound facts. Needs sound analysis; says so when it is not set
        up or not reachable. Treat the path as a suggestion for your own ordering.
        """
        return await tools.guarded(lambda: tools.sound_path(start_song_id, end_song_id, steps))

    @mcp.tool(annotations=read)
    async def find_listened_together(
        seed_song_ids: list[str] | None = None,
        seed_tracks: list[SeedTrack] | None = None,
        count: int = 30,
    ) -> CallToolResult:
        """Find songs that people listen to together with up to 5 seed songs: library songs
        by Navidrome song ID and/or any songs by artist and title. Uses the user's chosen
        source of similar songs: ListenBrainz's listening sessions (with Navidrome's own
        similar songs for seeds it does not know), Last.fm's similar songs with
        ListenBrainz's, or Navidrome's own (library songs only); sources says how each
        answered. Returns up to 100 songs, those on several lists and high on them
        first, each with artist, title and the sources that list it; the seeds are left out.
        Names only: the songs may or may not be in the library or the catalog - find them
        with search_library or search_catalog, or submit them as exact artist/title tracks
        to create_playlist. Only names are sent to the sources, never the user's account or
        history. Suggestions are hints for your own judgment.
        """
        return await tools.guarded(
            lambda: tools.listened_together(seed_song_ids or [], seed_tracks or [], count)
        )

    @mcp.tool(annotations=write)
    async def prepare_playlist_audio(playlist_id: str, idempotency_key: str) -> CallToolResult:
        """Prepare server audio for an owned native playlist only on explicit user request.
        Requires downloads permission, no AI/history. Snapshots up to the installation's
        playlist entry limit (limits.audio_preparation_entries in get_capabilities);
        returns a durable asynchronous batch. This does not copy files onto a device
        or change playlist membership. Keep the same key and playlist ID after a lost
        response; changed input conflicts. Inspect progress to verify completion.
        """
        return await tools.guarded(lambda: tools.prepare_audio(playlist_id, idempotency_key))

    @mcp.tool(annotations=read)
    async def get_audio_preparation(
        batch_id: str, offset: int = 0, limit: int = 30
    ) -> CallToolResult:
        """Read this connection's preparation progress and bounded song outcomes with status
        permission. complete confirms server audio availability; finished may contain
        failures. Neither confirms copies on a device. Poll a bounded number of times.
        """
        return await tools.guarded(lambda: tools.audio_status(batch_id, offset, limit))

    @mcp.tool(annotations=read)
    async def list_audio_preparations(offset: int = 0, limit: int = 30) -> CallToolResult:
        """List bounded preparation batches submitted by this OAuth connection, with status
        permission. Retains access after downloads permission is removed.
        """
        return await tools.guarded(lambda: tools.audio_list(offset, limit))

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=True, open_world_hint=True
        )
    )
    async def manage_audio_preparation(
        batch_id: str, action: Literal["retry", "resume", "cancel"]
    ) -> CallToolResult:
        """Manage this connection's server preparation only when explicitly requested, with
        downloads permission. retry requeues failed songs; resume requeues paused songs
        after reauthorization or restart. cancel stops new songs and retains completed
        audio; bounded active writes and shared app downloads may finish. Read back
        progress. Does not remove files or change native playlist membership.
        """
        return await tools.guarded(lambda: tools.audio_manage(batch_id, action))

    @mcp.tool(annotations=write)
    async def create_playlist(request: PlaylistRequest, idempotency_key: str) -> CallToolResult:
        """Create and publish exactly the requested playlist. The main path: choose the
        songs yourself and send them as ordered artist/title `tracks`, or tracks with just
        a `ref` from get_suggestions (requires history permission), with the user's wish
        and constraints in `prompt` (saved as the playlist's brief). A description alone
        needs Shijhon's server AI. When the user relates the request to a playlist or songs
        they have ("more energetic than my Evening mix"), find them with
        get_native_playlists or search_library; with a description, pass their IDs in
        request.reference_playlists or request.reference_songs. Song facts and sound
        analysis are approximate optional hints: your own musical knowledge comes first.
        Daily/weekly cadence needs an explicit user request, saved instructions and server
        AI. Context defaults off. Keep one key and identical input through recovery.
        Publication may add library placeholders, not download audio. preview=true waits for
        review (review_playlist_preview or the dashboard).
        Every field, including name and tracks, goes inside `request`. max_per_artist
        defaults to 2 and goes up to 10; pass a higher value when your tracks repeat an
        artist. With explicit tracks, `count` defaults to their number. Send the user's
        larger target to check how many tracks count as done.
        The answer waits a few seconds for the work to finish. If `state` is not yet
        final, `next` says what to call, and `playlist_id` stays empty until the first
        publication.
        Explicit tracks: each resolves to the library's recording, else the catalog's (the
        original release when several versions match). Explicit hidden choices stay and
        are labeled. Check done_percent and minimum. A short list waits for review in a
        preview. get_playlist_request's `tracks` reports every track's outcome
        and, for a left-out one, its reason and candidates. Discard a short preview
        before adding or replacing tracks. require_all=true publishes all or none.
        """
        return await tools.guarded(lambda: tools.create(request, idempotency_key))

    @mcp.tool(annotations=write)
    async def add_playlist_tracks(
        request_id: str, tracks: list[TrackChange], idempotency_key: str
    ) -> CallToolResult:
        """Add tracks to one of the user's published agent-curated playlists (or one whose
        tracks all failed), without a new request. `request_id` is the Shijhon request ID
        (`id` in create_playlist's answer or list_playlist_requests), not a Navidrome
        playlist ID. The playlist's max_per_artist still applies. A track with `replaces`
        (a left-out track's position in the request's `tracks` report) takes its place;
        others go at the end. Published tracks stay; still unresolved ones are looked up
        again; the same playlist is republished. Refused when the playlist was edited in
        Navidrome since publication: then use replace_playlist_tracks. Use a new key for
        each addition and keep it through recovery. Songs in the answer's `published_songs`
        are the finished result; otherwise follow its `next`.
        """
        return await tools.guarded(
            lambda: tools.add(request_id, TrackAddition(tracks=tracks), idempotency_key)
        )

    @mcp.tool(annotations=read)
    async def get_playlist_request(request_id: str) -> CallToolResult:
        """Read one of the user's Shijhon playlists, whoever made it. `live` says whether
        it has been published. `brief` and `published_songs` (with each `song_id`) describe
        the published playlist, and `user_edits` lists the songs the user removed or added
        in their apps. `state`, `run`, `selected` and `tracks` (each requested track's
        outcome) describe the latest run, which can be waiting or failed while the published
        songs stay live. A discarded run changes nothing, so a live playlist then reads as
        `published` and the run is listed under `discarded_run`. `next` says what to call
        when something is still to do. Songs of a playlist you did not make need library
        permission (and history if history chose them). Only `published` confirms verified
        native publication. Retain the request ID and use this after uncertain submissions.
        """
        return await tools.guarded(lambda: tools.request(request_id))

    @mcp.tool(annotations=read)
    async def list_playlist_requests(
        limit: int = 30,
        offset: int = 0,
        kind: Literal["all", "agent_curated", "described", "discovery", "import"] = "all",
    ) -> CallToolResult:
        """List the user's Shijhon playlists, newest first: those made on the dashboard, by
        this agent or by other agents, discovery mixes and imports, with state and refresh
        state. `live` says whether it has been published. A live playlist whose latest run
        was discarded reads as `published`, with `latest_run_state` beside it. Read one with
        get_playlist_request.
        """
        return await tools.guarded(lambda: tools.listing(limit, offset, kind))

    @mcp.tool(annotations=write)
    async def retry_playlist_request(request_id: str) -> CallToolResult:
        """Retry the same failed/uncertain run after diagnosis, preserving frozen selections.
        Do not create another playlist or retry indefinitely.
        """
        return await tools.guarded(lambda: tools.request(request_id, "retry"))

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=True, open_world_hint=False
        )
    )
    async def manage_playlist_refresh(
        request_id: str,
        action: Literal["pause", "resume", "refresh", "preview", "forget_edits"],
        song_ids: list[str] | None = None,
    ) -> CallToolResult:
        """Shijhon's own refreshes of a described playlist (saved instructions, server AI)
        or a discovery mix (history permission), only when requested: pause/resume
        daily or weekly refreshes, or refresh once (`preview` waits for review). They run
        while you are offline. Refresh an agent-curated playlist with
        replace_playlist_tracks instead. `forget_edits` makes refreshes and replacements
        forget the songs the user removed or added, so removed songs may come back: all of
        them, or only `song_ids` (as `user_edits` lists them), for example to put one song
        back. The result's `forgotten` counts them; only when the user asks. Does not
        change the Navidrome playlist.
        """
        return await tools.guarded(lambda: tools.request(request_id, action, song_ids))

    register_playlist_tools(mcp, tools)
    register_taste_tools(mcp, tools)
    register_library_tools(mcp, tools)
    register_admin_tools(mcp, tools)

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False, open_world_hint=False
        )
    )
    async def configure_playlist_connection(choices: Choices) -> CallToolResult:
        """Save this user's choice among administrator-approved server AI models only when the
        user requests it, with settings permission. Blank uses the administrator's default.
        Shijhon uses it for description-based and recurring
        playlists; this does not change the external agent's model. Sources of listening
        history, similar songs and tags, Last.fm keys, credentials and endpoints use the
        signed-in setup page; runner installation/authentication
        belongs on the server. Never ask for credentials in chat.
        """
        return await tools.guarded(lambda: tools.configure(choices))

    return tools

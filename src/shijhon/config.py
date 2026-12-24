"""Configuration: a TOML file plus ``SHIJHON_*`` environment overrides.

Nested keys use a double underscore in the environment, for example
``SHIJHON_NAVIDROME__URL``. The Navidrome password can be given inline or through
``navidrome.password_file`` so deployments can keep it out of the configuration file.
"""

from __future__ import annotations

import copy
import functools
import ipaddress
import os
import re
import tomllib
from pathlib import Path, PurePosixPath
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import (
    AnyHttpUrl,
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SecretStr,
    ValidationInfo,
    create_model,
    field_validator,
    model_validator,
)
from pydantic_settings import (
    BaseSettings,
    EnvSettingsSource,
    InitSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from shijhon.catalog import plugin

# A public path prefix ([server] path_prefix): its parts in unreserved characters only.
PATH_PREFIX = re.compile(r"(?:/[A-Za-z0-9_~-][A-Za-z0-9._~-]*)+")


class ServerSettings(BaseModel):
    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=1, le=65535)
    # A request body that is not a form (the JSON client profile of getTranscodeDecision)
    # is read for the handlers up to this size; a larger one streams through behind them.
    # Forms are read as far as Navidrome reads them (10 MiB), whatever this says.
    max_parsed_body_bytes: int = Field(default=1024 * 1024, ge=0)
    # How long a successful credential check is reused (seconds).
    credential_cache_seconds: float = Field(default=60.0, ge=0, allow_inf_nan=False)
    # Navidrome's reverse-proxy user header (its ExtAuth.UserHeader). Never passed on to
    # Navidrome (nor Remote-User, its default) unless reverse_proxy_auth is on: then it goes
    # on from trusted_proxies only - users signed in by the proxy in front.
    reverse_proxy_user_header: str = "Remote-User"
    reverse_proxy_auth: bool = False
    # The dashboard under /shijhon/ (Navidrome admins only). Off: that path goes to Navidrome
    # like any other.
    dashboard: bool = True
    # Whether something starts Shijhon again when it exits (a service manager that restarts
    # it): the dashboard then offers "Restart Shijhon", which stops Shijhon with an exit
    # status that is not 0. Not needed in a container, where Shijhon is the first process
    # and the container's restart policy does it.
    restart_by_supervisor: bool = False
    # Reverse proxies in front of Shijhon (addresses or networks): for them the last
    # address in X-Forwarded-For that is not one of them is the client's - the address
    # Navidrome's login limits count and the dashboard's sign-in limit; they must
    # append to X-Forwarded-For. Loopback by default; add a private network (e.g.
    # "172.16.0.0/12" for Docker) when the proxy runs there.
    trusted_proxies: list[str] = Field(default_factory=lambda: ["127.0.0.0/8", "::1/128"])
    # The path Shijhon is reached under at its public address, such as "/music" for
    # https://example.com/music/. The reverse proxy passes requests on with it; any other
    # path is answered "not found" here and never reaches Navidrome. Empty: at the root.
    # Navidrome's own BaseURL is the path of [navidrome] url, and may be another.
    path_prefix: str = ""

    @field_validator("path_prefix")
    @classmethod
    def _path_prefix(cls, value: str) -> str:
        """Without a slash at its end. Only letters, digits, "-", "_", "~" and "." in its
        parts, none of which begins with a dot: such a path is spelled one way, escaped or
        not, so a request under it cannot be told apart from one that only looks so."""
        # One slash at the end is forgiven, and "/" is the root; "//" is a typing error.
        prefix = value[:-1] if value.endswith("/") else value
        if value.endswith("//") or (prefix and PATH_PREFIX.fullmatch(prefix) is None):
            raise ValueError(
                'Enter a path such as "/music": it begins with a slash, and its parts hold'
                ' letters, digits, "-", "_", "~" and "." only and do not begin with a dot'
            )
        return prefix

    @field_validator("trusted_proxies")
    @classmethod
    def _networks(cls, value: list[str]) -> list[str]:
        for item in value:
            ipaddress.ip_network(item, strict=False)  # ValueError names the bad entry
        return value


# Plain HTTP for the agent address (``agents.private_http``): any host name (the owner's
# network resolves it), and of addresses only those of a private network.
PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "100.64.0.0/10",  # carrier-grade NAT, also Tailscale's addresses
        "fc00::/7",  # unique local
        "127.0.0.0/8",
        "::1/128",
    )
)
LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")


def private_host(host: str) -> bool:
    """Whether ``host`` may be reached over plain HTTP with ``agents.private_http``: a name,
    or an address in :data:`PRIVATE_NETWORKS` (a public address is refused)."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return bool(host.rstrip("."))
    return any(address in network for network in PRIVATE_NETWORKS)


class AgentSettings(BaseModel):
    # Accept an http:// public_url whose host is a name or a private address (``private_host``):
    # sign-in passwords and agent tokens then travel unencrypted on that network. Off: HTTP
    # only on loopback. (Before public_url: its check reads it.)
    private_http: bool = False
    # Canonical public origin (scheme/host/port), without a path. Empty disables MCP.
    public_url: str = ""

    @field_validator("public_url")
    @classmethod
    def canonical_url(cls, value: str, info: ValidationInfo) -> str:
        if not value:
            return ""
        url = urlsplit(value)
        if (
            not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
            or url.path not in ("", "/")
            or url.scheme not in ("https", "http")
        ):
            raise ValueError(
                "Enter an HTTPS address without a path, such as https://music.example.com"
            )
        canonical = str(AnyHttpUrl(value)).rstrip("/")
        host = urlsplit(canonical).hostname or ""
        if url.scheme == "http" and host not in LOOPBACK_HOSTS:
            if not private_host(host):
                raise ValueError(
                    "Plain HTTP is only for this machine or a home network: use HTTPS for this"
                    " address"
                )
            if not info.data.get("private_http"):
                raise ValueError(
                    "Plain HTTP on a home network is off (agents.private_http): turn it on to"
                    " use this address, or use HTTPS"
                )
        return canonical


class NavidromeSettings(BaseModel):
    # Navidrome's address. A path in it is Navidrome's own BaseURL (for example
    # "http://127.0.0.1:4533/music"): every request to Navidrome goes under it.
    url: str = "http://127.0.0.1:4533"
    # Navidrome's Unix socket (its Address "unix:<path>"): Shijhon connects there instead
    # of to url's host and port. url (http://, a name that resolves nowhere, e.g.
    # "http://navidrome.invalid") then gives only the Host header of Shijhon's own calls.
    socket: Path | None = None
    # Service account (Navidrome admin) used for scans and verification.
    user: str = ""
    password: SecretStr | None = None
    password_file: Path | None = None
    # Library that holds the owned files and the placeholder folder.
    library_id: int = Field(default=1, ge=1)
    # Match Navidrome's Subsonic.ArtistParticipations when its default is changed.
    artist_participations: bool = False
    # The library root as Shijhon sees it on disk.
    library_path: Path | None = None
    # Client name Shijhon uses for its own Subsonic calls.
    client_name: str = "shijhon"
    timeout_seconds: float = Field(default=30.0, gt=0, allow_inf_nan=False)
    # Navidrome's Scanner.PurgeMissing, when its configuration cannot be read (Navidrome's
    # DevUIShowConfig is off): placeholders are written only with "never".
    purge_missing: str = ""
    # Whether anyone uses a placeholder (every user's favorites, plays, playlists,
    # queues...): without one of these two, no cleanup.
    # The usage export: a small file with only what the cleanup reads, made beside
    # Shijhon by `shijhon usage-export` (the Compose file's "usage-export" service, or a
    # timer on the host) - Shijhon then never sees Navidrome's database.
    usage_export_path: Path | None = None
    # Or Navidrome's database itself (navidrome.db), mounted read only: it also holds
    # Navidrome's secrets and its users' passwords, which Shijhon then can read.
    # With both set the export is read (said at startup): a deployment moving from the
    # one to the other is not kept from starting by it.
    database_path: Path | None = None

    @field_validator("url")
    @classmethod
    def _base_path(cls, value: str) -> str:
        """Without a slash at its end; its path (Navidrome's BaseURL) spelled like a public
        path prefix, and nothing after it."""
        url = urlsplit(value)
        path = url.path.rstrip("/")
        if url.query or url.fragment or (path and PATH_PREFIX.fullmatch(path) is None):
            raise ValueError(
                "navidrome.url is Navidrome's address, with its BaseURL as the path if it has"
                ' one, such as "http://127.0.0.1:4533/music"'
            )
        return value.rstrip("/")

    @model_validator(mode="after")
    def _socket(self) -> NavidromeSettings:
        if self.socket is not None:
            if not self.socket.is_absolute():
                raise ValueError("navidrome.socket must be an absolute path")
            if urlsplit(self.url).scheme != "http":
                raise ValueError("with navidrome.socket, navidrome.url must be an http:// address")
        return self

    def service_password(self) -> str:
        if self.password is not None:
            return self.password.get_secret_value()
        if self.password_file is not None:
            return self.password_file.read_text().strip()
        return ""


class PlaceholderSettings(BaseModel):
    # Folder inside the library root that holds all placeholders.
    folder: str = "_shijhon"
    # Navidrome accounts (user names) that see only songs whose audio is in the library -
    # owned and imported files, delivered audio - and whose requests never start a
    # delivery: for an analyzer that downloads every song (views/real_audio.py).
    real_audio_accounts: list[str] = Field(default_factory=list)

    @field_validator("real_audio_accounts")
    @classmethod
    def _accounts(cls, value: list[str]) -> list[str]:
        names = [name.strip() for name in value]
        if any(not name for name in names):
            raise ValueError("placeholders.real_audio_accounts lists an empty user name")
        return names


class MusicImportSettings(BaseModel):
    """Retained personal originals use a separately provisioned writable folder."""

    enabled: bool = False
    folder: str = "_imports"
    max_file_bytes: int = Field(default=2 * 1024**3, ge=1)
    max_job_bytes: int = Field(default=512 * 1024**3, ge=1)
    max_job_files: int = Field(default=100_000, ge=1, le=1_000_000)
    max_owner_jobs: int = Field(default=4, ge=1, le=100)
    max_owner_bytes: int = Field(default=512 * 1024**3, ge=1)
    max_global_bytes: int = Field(default=1024**4, ge=1)
    min_free_bytes: int = Field(default=5 * 1024**3, ge=0)
    max_uploads: int = Field(default=2, ge=1, le=32)
    upload_seconds: int = Field(default=1800, ge=1, le=86400)
    validation_seconds: int = Field(default=15, ge=1, le=300)

    @field_validator("folder")
    @classmethod
    def _folder(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,79}", value):
            raise ValueError("music_imports.folder must be a directory name inside the library")
        return value

    @model_validator(mode="after")
    def _limits(self) -> MusicImportSettings:
        if not self.max_file_bytes <= self.max_job_bytes <= self.max_owner_bytes:
            raise ValueError("Music import file, job and account byte limits must increase")
        if self.max_owner_bytes > self.max_global_bytes:
            raise ValueError("The music import account byte limit exceeds the global limit")
        return self


class DeliverySettings(BaseModel):
    """Defaults only: every source setting is meant to be edited in the dashboard."""

    model_config = ConfigDict(allow_inf_nan=False)

    # A new step's time in the add-ons' plan (when the next step's add-ons join a play's
    # start), and an add-on's time for a download, for one without its own
    # (``[[addons]] step_seconds``, ``budget_seconds``; the Add-ons page).
    budget_seconds: float = Field(default=9.0, gt=0, le=600)
    pin_ttl_seconds: float = Field(default=1800.0, gt=0)
    cooldown_seconds: float = Field(default=30.0, ge=0)
    seek_timeout_seconds: float = Field(default=15.0, gt=0)
    # One request to an add-on, outside a play (an add-on's own longer time for a download
    # counts too); in a play an app waits on, its requests for the song may take until the
    # app stops waiting.
    request_timeout_seconds: float = Field(default=10.0, gt=0)
    download_timeout_seconds: float = Field(default=180.0, gt=0)
    # The add-ons' plan (their order on the Add-ons page, ``[[addons]] with_previous``)
    # starts the add-ons of a step together for a song someone waits for; the first to
    # deliver audio plays and the others are stopped. ``ready_checks``: ask the add-ons
    # that can tell whether they have the song ready - one that does takes over after
    # ``ready_handover_seconds`` without audio (0: it goes first), one that does not goes
    # last.
    ready_checks: bool = False
    ready_handover_seconds: float = Field(default=4.5, ge=0, le=600)
    # An add-on cools down (cooldown_seconds) after this many timeouts without a delivery
    # in between, and again after each further one until it delivers.
    cooldown_timeouts: int = Field(default=2, ge=1)
    # An add-on still trying when another has sent the song counts a timeout (toward its
    # cooldown) once it is past its step's time and this many times its usual time to first
    # audio; one with no usual time, past its step's time (the last step, which has no time
    # of its own, counts budget_seconds as its time). Its own (``[[addons]] slow_after``)
    # comes first.
    slow_after: float = Field(default=2.0, ge=1, le=10)
    # Any add-on cools down (cooldown_seconds) after this many errors in a row (an HTTP 5xx,
    # no connection, a broken answer; not a miss, a refusal or a slow answer) without a
    # delivery in between, and again after each further one until it delivers. 0: off.
    cooldown_errors: int = Field(default=3, ge=0)
    # A client's whole wait for the first byte, whatever the routing and the add-ons' own
    # budgets: below typical client request timeouts.
    max_wait_seconds: float = Field(default=30.0, gt=0)
    availability_timeout_seconds: float = Field(default=2.0, gt=0)
    # A recording an add-on did not have is not asked of it again for this long (0: off).
    miss_hours: float = Field(default=24.0, ge=0)
    # Delivered audio whose length (read from its first bytes: FLAC, MP3, MP4 with its index
    # first) differs from the catalog's by more than the larger of these is another
    # recording: not used, the next source is tried, and that add-on is not asked for the
    # recording again for a while. Both 0: no check.
    length_tolerance_seconds: float = Field(default=10.0, ge=0)
    length_tolerance_percent: float = Field(default=5.0, ge=0, le=100)
    # A new routing of a song whose routing failed a moment ago (a client's retry) skips the
    # add-ons that failed for it or lacked it within this long, and goes to the others;
    # after it every add-on is tried again. 0: every retry tries them all.
    retry_skip_seconds: float = Field(default=60.0, ge=0)
    # With ready_checks: when no add-on has a song ready, ask one that said "not now" to
    # prepare it for the next play.
    prepare_when_not_ready: bool = False
    # A song whose whole audio Shijhon received while streaming it to an app - it reads an
    # answer on to its end while the app keeps its connection - replaces its silent
    # placeholder, as a download does. Off, that audio is only held for the play's ranges.
    keep_streamed_audio: bool = False
    # A stream an app asks for in MP3, Opus or AAC (or at a lower bitrate) that Navidrome
    # would convert is converted by Shijhon as the add-on's audio arrives, at most this
    # many at once; past it, and for what cannot be streamed so, the song is downloaded
    # first and Navidrome converts it. 0: every conversion downloads first.
    stream_conversions: int = Field(default=4, ge=0, le=64)
    # Audio in place of placeholders - downloaded, or kept from streams - goes back to the
    # silent placeholder after this many days without use, and the least recently used
    # first past this many GB in all (0: never by age, no size limit).
    delivered_days: float = Field(default=30.0, ge=0)
    delivered_gb: float = Field(default=10.0, ge=0)
    # Per user (0: no limit): songs being looked up at the add-ons at
    # once (more wait their turn), download-first fetches at once (more wait), and
    # download-first fetches an hour (that many at once, then one every hour / that number,
    # in order: a large sync slows down instead of failing). The song being played never
    # waits behind them.
    user_routings: int = Field(default=4, ge=0)
    user_downloads: int = Field(default=4, ge=0)
    user_downloads_per_hour: int = Field(default=0, ge=0)
    # ... of which this many may start at once after a quiet while (a first offline
    # sync starts with a few downloads, not with the whole hour's); then one every hour /
    # user_downloads_per_hour. 0: the whole hour's allowance at once.
    user_download_burst: int = Field(default=4, ge=0)
    # Per add-on, whoever asks - all users, their clients and
    # Shijhon's own background work together: the API requests one add-on is sent a second
    # (its manifest, lookups, link requests, availability checks; 0: no limit), how many may
    # go at once after a quiet moment, and the audio requests being opened there at once
    # (until their answers start; 0: no limit). The song being played goes first. One
    # add-on is its address (scheme, host and port) and the id in its manifest: add-ons at
    # one address count separately, one added twice shares them; a manifest read before
    # the add-on is known waits at its address (and counts at the add-on too). An add-on
    # can have its own
    # ([[addons]] requests_per_second, request_burst, audio_openings; the dashboard's
    # Add-ons page): raise them for an add-on of your own, not for someone else's.
    addon_requests_per_second: float = Field(default=5.0, ge=0, le=1000)
    addon_request_burst: int = Field(default=10, ge=1, le=1000)
    addon_audio_openings: int = Field(default=4, ge=0, le=1000)
    # Whole-file bulk acquisitions: installation-wide, per independent add-on/backend (one
    # add-on as above, joined with others by capacity_group), and starts whose audio is not
    # ready yet. 0 turns that cap off.
    bulk_downloads: int = Field(default=4, ge=0, le=1000)
    addon_downloads: int = Field(default=2, ge=0, le=1000)
    addon_preparations: int = Field(default=1, ge=0, le=1000)
    # Warm-ahead: open the next songs when one starts playing - the next ones in the
    # client's saved queue, else in its album.
    warm_ahead_depth: int = Field(default=2, ge=0, le=20)
    # Warm-ahead jobs at the add-ons at once, for all listeners together: more wait
    # their turn (a job opens its songs one after the other).
    warm_ahead_jobs: int = Field(default=2, ge=1, le=20)
    warm_ahead_budget_seconds: float = Field(default=60.0, gt=0)
    # It starts this long after a play's first byte, once the client's reports and its own
    # requests around the start are in.
    warm_ahead_delay_seconds: float = Field(default=2.0, ge=0)
    # A client that fetches upcoming songs itself gets no warm-ahead for this long; a
    # "now playing" report counts for this long.
    prefetch_memory_seconds: float = Field(default=600.0, gt=0)
    # A play at byte zero is a fetch ahead when the same client started another song within
    # this time and does not report this one as playing: the primary alone, one at a
    # time per client, after the song being played. 0: every play is routed alike.
    ahead_window_seconds: float = Field(default=0.5, ge=0)
    # Links to a DASH manifest (segments rather than one file): the segments are joined
    # into one file, which is then served like any other. Needs ffmpeg on the PATH (without
    # it they are not played, and the next add-on is asked). HLS playlists are joined the
    # same way whatever this says (ffmpeg and its ffprobe); the dash_* settings below are
    # for them too, except dash_start: an HLS song is always joined first.
    dash: bool = True
    # Of several qualities in one manifest, the highest within this range: kbit/s, and
    # lossless above them all (a bitrate within 5 % of a bound counts as at it). A song with
    # no quality in it is not played from that add-on: the next one is asked. "any" to
    # "lossless": the best there is.
    # The lowest audio quality a person hears from a file, unless they chose their own on
    # their Audio quality page. A number: compressed audio (MP3, AAC, Opus...) needs at
    # least this many kbit/s and 44.1 kHz, and lossless audio (FLAC, ALAC...) is always
    # accepted; "lossless": lossless audio only; "any": every file. A file below it plays
    # from the add-ons when they have the song in a quality not known to be lower, and
    # never stands in for a catalog song.
    quality_default: Literal["any", "128", "160", "192", "256", "320", "lossless"] = "192"
    dash_quality_from: Literal["any", "128", "192", "256", "320", "lossless"] = "any"
    dash_quality_to: Literal["128", "192", "256", "320", "lossless"] = "lossless"
    # "at_once": a DASH song plays from its first segments on, served as its library file
    # (a FLAC, an MP3 or an M4A assembled while the segments arrive; each segment's first
    # bytes asked for first); "complete": once all are joined into that file first.
    dash_start: Literal["at_once", "complete"] = "at_once"
    dash_segments_at_once: int = Field(default=4, ge=1, le=16)
    # DASH songs joined at once, for all listeners together, besides the songs being played
    # (they never wait, and count): more wait their turn. A join goes on after the request
    # that started it gave up, for up to max_wait_seconds, so that the app's retry gets it.
    dash_joins_at_once: int = Field(default=3, ge=1, le=20)
    # Joined files are kept for later plays and seeks, the least recently used going first
    # past this size (never one being played).
    dash_cache_mb: int = Field(default=1024, ge=0)

    @field_validator("dash_quality_from", "dash_quality_to", "quality_default", mode="before")
    @classmethod
    def _quality(cls, value: Any) -> Any:
        """(A bitrate may be written as a number: 320.)"""
        return str(value) if isinstance(value, int) and not isinstance(value, bool) else value

    @model_validator(mode="after")
    def _check(self) -> DeliverySettings:
        order = ("any", "128", "192", "256", "320", "lossless")
        if order.index(self.dash_quality_from) > order.index(self.dash_quality_to):
            raise ValueError(
                f"delivery.dash_quality_from ({self.dash_quality_from}) is above"
                f" delivery.dash_quality_to ({self.dash_quality_to}): the range has no"
                " quality in it; lower the first or raise the second"
            )
        if self.max_wait_seconds < self.budget_seconds:
            raise ValueError(
                f"delivery.max_wait_seconds ({self.max_wait_seconds:g} s) is below a"
                f" step's time delivery.budget_seconds ({self.budget_seconds:g} s):"
                " a client would give up before an add-on had its chance; raise"
                " max_wait_seconds or lower budget_seconds"
            )
        return self


class CatalogSettings(BaseModel):
    """The catalog for search, artist pages and catalog albums. None is
    configured by default: ``kind`` selects a catalog adapter the installation provides
    (``shijhon.catalog.plugin``), whose own settings - its region, its credentials, its
    request rate - live in this section too (``catalog_settings(kind)``)."""

    model_config = ConfigDict(allow_inf_nan=False)

    kind: str = "none"  # "none", or the name of an installed catalog adapter
    cache_seconds: float = Field(default=3600.0, ge=0)  # catalog answers are reused this long
    timeout_seconds: float = Field(default=15.0, gt=0)
    # Cover images written for catalog-only albums (pixels).
    artwork_size: int = Field(default=1200, ge=100, le=4000)
    # Resized catalog covers are kept in the state directory (``artwork/``) this long, up
    # to this size (the oldest go first); 0: none kept on disk (a few in memory). The covers'
    # addresses are kept there too (``index.sqlite3``, small), whatever this says.
    artwork_cache_mb: int = Field(default=1024, ge=0)
    artwork_cache_days: float = Field(default=30.0, gt=0)
    # Catalog covers are fetched at the next of these sizes up from the one a client asks
    # for (image servers tend to answer their common sizes at once and render others first,
    # measured 0.35-0.6 s a cover; a cover kept at a common size also serves more requests);
    # empty: exactly the size asked for.
    cover_sizes: list[int] = Field(
        default_factory=lambda: [100, 150, 200, 250, 300, 400, 500, 600, 800, 1000, 1200]
    )
    # The covers of the first catalog items of an artist page or a search result are
    # fetched ahead, in the background, at the size the client asks for (known from its
    # cover requests), this many at a time; 0: none.
    prefetch_covers: int = Field(default=50, ge=0)
    prefetch_parallel: int = Field(default=4, ge=1)
    # A client shown this many pages with catalog items within the window is walking
    # pages, not looking at one: nothing is fetched ahead for it meanwhile.
    prefetch_burst_pages: int = Field(default=4, ge=2)
    prefetch_burst_seconds: float = Field(default=10.0, gt=0)
    # Clean and explicit versions of one album or song: show the explicit one, the
    # clean one, or both. A catalog without such flags: one of them.
    twins: Literal["explicit", "clean", "both"] = "explicit"
    # The daily cap on adding: how many catalog releases one account that is not a
    # Navidrome administrator may add to the library within 24 hours, whatever the way
    # (an app, a playlist, an import, an agent). 0: no limit.
    user_releases_per_day: int = Field(default=0, ge=0, le=100_000)
    # Library artists Navidrome has no picture for get the catalog artist's, uploaded to
    # Navidrome as a person would set one (``artist_pictures``). Off: those Shijhon set are
    # removed again.
    artist_pictures: bool = True
    # Files whose one artist text names several artists ("A, B") get the multi-valued
    # artists tag from a catalog's list of them, when their text is exactly those names
    # (``artist_lists``). Off: Shijhon's changes to files still as it left them go again.
    artist_lists: bool = True
    # ... also files in the music folder (not only imports' and placeholders): the folder
    # must then be writable for Shijhon. Off: those it changed, still as it left them, are
    # given back (``artist_lists_library``, the owner's opt-in).
    artist_lists_library: bool = False
    # More catalogs asked for those lists, after the configured one: installed catalog
    # adapters by kind, e.g. ["musicbrainz"] (``artist_lists_catalogs``). Each is built with
    # its adapter's own settings at their defaults and asked at the library pass's pace; one
    # that is not installed or cannot be built is logged at startup and passed over.
    artist_lists_catalogs: list[str] = Field(default_factory=list)
    # New releases of the artists an account follows (``new_releases.py``; each person
    # turns it on for themselves on the dashboard): a release counts as new for this many
    # days. 0: nobody can turn it on, and nothing is checked or shown.
    new_releases_days: int = Field(default=30, ge=0, le=365)
    # ... and one account's daily check asks the catalog about this many artists at most,
    # the strongest first (those set to Always follow and those not looked at for a week
    # before them).
    new_releases_artists_per_day: int = Field(default=150, ge=1, le=5000)

    @field_validator("kind")
    @classmethod
    def _installed(cls, value: str) -> str:
        if value != plugin.NONE:
            plugin.adapter(value)  # ValueError: not installed (it says what is)
        return value

    @field_validator("artist_lists_catalogs")
    @classmethod
    def _kinds(cls, value: list[str]) -> list[str]:
        """Each kind once, in the given order, as adapters are named (lower case). Kinds
        that are not installed are kept: they are passed over at startup, not refused."""
        kinds = (kind.strip().lower() for kind in value)
        return list(dict.fromkeys(kind for kind in kinds if kind))

    @field_validator("cover_sizes")
    @classmethod
    def _sizes(cls, value: list[int]) -> list[int]:
        """In order, each once (the file, the environment and the dashboard agree)."""
        if any(size < 1 or size > 1200 for size in value):
            raise ValueError("cover sizes are from 1 to 1200 px")
        return sorted(set(value))


CORE_CATALOG_KEYS = frozenset(CatalogSettings.model_fields)


def catalog_settings(kind: str) -> type[CatalogSettings]:
    """The ``[catalog]`` section's settings with the adapter ``kind``: Shijhon's own and
    the adapter's declared ones, as one model (so the file, the environment and the
    dashboard treat them alike). Shijhon's own alone for "none", an adapter without
    settings, or one that is not installed (``kind`` is then refused when validated)."""
    adapter = plugin.find(kind) if kind != plugin.NONE else None
    if adapter is None or adapter.settings is None:
        return CatalogSettings
    return _with_adapter(kind, adapter)


@functools.cache
def _with_adapter(kind: str, adapter: plugin.Adapter) -> type[CatalogSettings]:
    assert adapter.settings is not None
    bases: tuple[type[BaseModel], ...] = (CatalogSettings, adapter.settings)
    model = create_model(f"CatalogSettings[{kind}]", __base__=bases)
    assert issubclass(model, CatalogSettings)
    return model


def one_choices(kind: str) -> tuple[tuple[str, ...], ...]:
    """The catalog settings that are one choice each (the adapter's declaration)."""
    adapter = plugin.find(kind)
    return adapter.one_choice if adapter is not None else ()


class SearchSettings(BaseModel):
    """Catalog additions to search results and artist pages."""

    # Shorter queries get Navidrome's answer only (search-as-you-type's first keystrokes).
    min_query_length: int = Field(default=3, ge=1)
    # The longest a search result or an artist page waits for the catalog: answered
    # as soon as the catalog has replied, and without the additions when it has not by
    # then (the lookup goes on: once it has succeeded, the same request has them). A search
    # answer may wait a second more for its entries' artist items (views/additions.py).
    budget_seconds: float = Field(default=8.0, gt=0, le=120)
    artist_pages: bool = True  # add the catalog releases missing from a library artist
    # Radio: the similar songs of a song, album or artist - in the library or only in the
    # catalog - and an artist's similar artists, as ListenBrainz ([listenbrainz]) and
    # Last.fm - for a caller who connected a Last.fm key for discovery mixes - list them
    # (views/radio.py). Off: Navidrome's own answer, as with neither.
    radio: bool = True
    # Artist discographies are saved: a saved list answers at once and is refreshed
    # in the background when older than this (top songs too).
    discography_max_age_days: float = Field(default=7.0, gt=0)
    # ... and the saved lists of radios and similar artists, when older than this.
    radio_max_age_days: float = Field(default=1.0, gt=0)
    # An app asking a saved radio for fewer songs than it holds gets them picked at random
    # from its top (views/radio.py, ``VARIED_TOP``), not always the first ones; the whole
    # list in an order that may vary. Off: the list's order.
    radio_varied_picks: bool = True
    # A client opening this many different artist pages without a saved discography within
    # the window is syncing: those pages get the library's answer alone.
    artist_sync_pages: int = Field(default=10, ge=2)
    artist_sync_seconds: float = Field(default=10.0, gt=0)
    # Search guard: a client sending this many different searches the catalog
    # would be asked for within the window gets the library's answers alone for a while.
    # Generous: typing never gets there.
    guard_searches: int = Field(default=60, ge=2)
    guard_window_seconds: float = Field(default=20.0, gt=0)
    guard_pause_seconds: float = Field(default=60.0, ge=0)
    # Advanced: catalog additions for song-only searches (no artists or albums asked for,
    # e.g. a client's "Tracks" search). On: an isolated one gets them, one catalog
    # lookup at a time; off: the library answers them all.
    song_only_additions: bool = True
    # Song-only searches from one client arriving in a burst - this many different ones
    # within the window, e.g. a client looking up each track of an album it opened - are
    # answered from the library alone until it has sent none for the pause. A term
    # that extends or shortens the previous one is the same search (typing). Song-only
    # searches sent one at a time also have the search guard's settings above.
    song_burst_searches: int = Field(default=4, ge=2)
    song_burst_seconds: float = Field(default=0.5, gt=0)
    song_burst_pause_seconds: float = Field(default=2.0, ge=0)
    # A song-only search waits this long before asking the catalog: the next search of a
    # burst arrives within milliseconds and supersedes it.
    song_settle_seconds: float = Field(default=0.15, ge=0)


class FillSettings(BaseModel):
    """Completing partly owned albums: an owned album a catalog release completes is shown
    complete in apps, and its missing songs are added to the library when someone uses one
    of them. A key this section does not have is refused (a removed setting left in a file
    is named at startup instead of being ignored)."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    # How long a view of an album never matched waits for its match (it goes on in the
    # background after, and the view gets the owned songs only).
    open_budget_seconds: float = Field(default=3.0, gt=0)
    # A client viewing this many different never-matched albums within the window is
    # syncing (clients fetch every album they list): those are matched in the background.
    sync_albums: int = Field(default=10, ge=2)
    sync_seconds: float = Field(default=10.0, gt=0)
    retry_hours: float = Field(default=1.0, gt=0)  # after a failed match (then doubling)
    # Between background matches (albums shown by searches and artist pages), and after
    # each track list change the background check writes: about one catalog request a
    # second.
    background_pause_seconds: float = Field(default=5.0, ge=0)
    # An owned album shown complete carries the complete album's song count and
    # length in album lists too (getArtist, search3, getAlbumList2, getStarred2);
    # off: lists keep Navidrome's counts until its missing songs are added.
    complete_lists: bool = True
    # After its albums, a run of the background check reads the track lists of releases
    # already in the library again - each about once a month, once a week while new - and
    # adds the tracks the catalog added since and corrects the lengths of songs nobody has
    # played; nothing else of a song changes. Off: lists stay as they were when their
    # releases were added.
    refresh_track_lists: bool = True
    # The background check, a paced pass over the whole library while completing albums is
    # on: its catalog requests, its first run after startup, and how often it looks again
    # for new albums.
    pass_requests_per_second: float = Field(default=1.0, gt=0)
    pass_start_seconds: float = Field(default=60.0, ge=0)
    pass_interval_hours: float = Field(default=6.0, gt=0)


class CleanupSettings(BaseModel):
    """Taking unused releases out of the library again. Fixed rules:
    only whole releases; anything used even once is kept; a use of an old ID adds a release
    back.
    Downloaded audio has its own limits (``[delivery] delivered_days``, ``delivered_gb``)."""

    # "dry_run" only lists what it would take out (logged; `shijhon cleanup` prints it),
    # "on" takes it out, "off" does neither. Needs [navidrome] usage_export_path (or
    # database_path).
    mode: Literal["off", "dry_run", "on"] = "off"
    # A release nobody has used is taken out this many days after it was added (checked
    # daily).
    unused_days: float = Field(default=30.0, gt=0)
    # Which releases: catalog albums added to the library (a commit), and the songs added
    # to complete partly owned albums (the album is then shown complete again, and its
    # songs are added again when one is used).
    catalog_albums: bool = True
    fills: bool = True


class AddonSettings(BaseModel):
    """An audio add-on (the add-on protocol) kept by the configuration file."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    base_url: SecretStr  # an add-on's URL often carries its configuration or a token
    # "loopback" for a worker on this machine, "private" for a LAN host.
    reach: Literal["public", "loopback", "private"] = "public"
    # The add-on's declared settings (may be secret too).
    settings: dict[str, Any] = Field(default_factory=dict, repr=False)
    # Its time for a download: how long it has when nobody waits (downloads, songs prepared
    # ahead, apps' fetches ahead), asked alone - e.g. a worker that prepares complete files;
    # not given: [delivery] budget_seconds.
    budget_seconds: float | None = Field(default=None, gt=0, le=600)
    # It starts together with the add-on before it in the list (one step of the plan).
    with_previous: bool = False
    # Its step's time in a play: when the next step's add-ons join (the add-ons of a step
    # have one); not given: [delivery] budget_seconds.
    step_seconds: float | None = Field(default=None, gt=0, le=600)
    # Its own [delivery] slow_after (times its usual time to first audio).
    slow_after: float | None = Field(default=None, ge=1, le=10)
    # Own limits on what Shijhon sends it (not given: [delivery] addon_requests_per_second,
    # addon_request_burst, addon_audio_openings): API requests a second (0: no limit), how
    # many at once after a quiet moment, audio requests being opened at once (0: no limit).
    requests_per_second: float | None = Field(default=None, ge=0, le=1000)
    request_burst: int | None = Field(default=None, ge=1, le=1000)
    audio_openings: int | None = Field(default=None, ge=0, le=1000)
    downloads: int | None = Field(default=None, ge=0, le=1000)
    preparations: int | None = Field(default=None, ge=0, le=1000)
    capacity_group: str = Field(default="", max_length=100)


class AudioMuseSettings(BaseModel):
    """The optional AudioMuse-AI connection: sound facts and sound-based suggestions for
    described playlists. Off while ``url`` is empty."""

    model_config = ConfigDict(allow_inf_nan=False)

    # AudioMuse-AI's address (a path in front of it is fine).
    url: str = ""
    # Its API token (a bearer token); sent only to ``url``.
    token: SecretStr | None = None
    # The name (or ID) AudioMuse-AI gives this Shijhon among its media servers; empty: its
    # default server. Song IDs between the two are then Navidrome's.
    server: str = Field(default="", max_length=200)
    # "loopback" for AudioMuse-AI on this machine, "private" for a LAN host.
    reach: Literal["public", "loopback", "private"] = "public"
    # The longest one request to AudioMuse-AI may take.
    timeout_seconds: float = Field(default=20.0, gt=0, le=300)
    # How often Shijhon reads the analysis of songs again (once after startup if older).
    sync_hours: float = Field(default=6.0, gt=0, le=720)

    @field_validator("url")
    @classmethod
    def _address(cls, value: str) -> str:
        value = value.strip()
        if not value:
            return ""
        url = urlsplit(value)
        if (
            url.scheme not in ("http", "https")
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
            or any(part in (".", "..") for part in url.path.split("/"))
        ):
            raise ValueError(
                "AudioMuse-AI's address needs http:// or https://, a host, and no sign-in,"
                " query or fragment."
            )
        return value.rstrip("/")

    @field_validator("server")
    @classmethod
    def _name(cls, value: str) -> str:
        value = value.strip()
        if not value.isprintable():
            raise ValueError("The server name has characters that cannot be shown.")
        return value

    def api_token(self) -> str:
        """The token, "" when none is set (AudioMuse-AI may run without one)."""
        return self.token.get_secret_value() if self.token is not None else ""


class PlaylistSettings(BaseModel):
    # Host-controlled executables only: dashboard users cannot supply commands or flags.
    codex_command: str = ""
    claude_command: str = ""
    # CLI accounts run as this process user. Enable only on a controlled installation.
    allow_cli: bool = False
    # API endpoints on this host/network need an explicit installation-level opt-in.
    allow_private_api: bool = False
    run_seconds: float = Field(default=900, gt=0, le=3600)
    ai_seconds: float = Field(default=180, gt=0, le=600)
    history_days: int = Field(default=90, ge=1, le=3650)
    history_pages: int = Field(default=100, ge=1, le=1000)
    candidate_limit: int = Field(default=160, ge=30, le=400)
    discovery_adapters: list[str] = Field(default_factory=list, max_length=4)
    import_max_entries: int = Field(default=50_000, ge=1000, le=1_000_000)
    import_max_bytes: int = Field(default=8 * 1024 * 1024, ge=1024, le=64 * 1024 * 1024)

    @field_validator("discovery_adapters")
    @classmethod
    def adapter_names(cls, names: list[str]) -> list[str]:
        if len(set(names)) != len(names) or any(
            not re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", name) for name in names
        ):
            raise ValueError("use distinct discovery adapter names")
        return names


class ListenBrainzSettings(BaseModel):
    """ListenBrainz's songs and artists listened together, next to Last.fm's similar ones:
    radio and similar artists, discovery mixes' candidates and an agent tool
    (``playlists/listenbrainz.py``). Only artist and song names and the MusicBrainz IDs
    ListenBrainz gives for them are sent, never an account or listening history."""

    model_config = ConfigDict(allow_inf_nan=False)

    enabled: bool = True
    # A ListenBrainz user token, for everyone (optional): a song ListenBrainz Labs' exact
    # lookup does not find with similar songs is then also looked up with ListenBrainz's
    # own metadata lookup, which needs one. Sent only to api.listenbrainz.org.
    token: SecretStr | None = None
    # The longest one request to ListenBrainz may take: its wait for a turn and its answer.
    timeout_seconds: float = Field(default=4.0, gt=0, le=30)

    def api_token(self) -> str:
        """The token, "" when none is set."""
        return self.token.get_secret_value().strip() if self.token is not None else ""


class NotificationSettings(BaseModel):
    """Notifications of states that need a person (``notifications.py``), sent through
    Apprise to the addresses an administrator gives. Off while ``urls`` is empty."""

    # One or more Apprise URLs (ntfy://, discord://, tgram://, mailto://, json://...),
    # separated by spaces, commas or new lines. They carry tokens: a secret.
    urls: SecretStr | None = None
    # What is reported, each when it begins (once while it lasts).
    addon_sign_in: bool = True
    cleanup_blocked: bool = True
    usage_export: bool = True
    import_review: bool = True
    playlist_refresh: bool = True
    short_mix: bool = False
    snapshot_skipped: bool = True

    @field_validator("urls")
    @classmethod
    def _apprise(cls, value: SecretStr | None) -> SecretStr | None:
        """Each address must be one Apprise can send to; the message names its place in
        the list, never the address (it holds a token)."""
        if value is None:
            return None
        addresses = notification_urls(value)
        if not addresses:
            return None
        from shijhon.notifications import unusable

        if found := unusable(addresses):
            raise ValueError(found)
        return SecretStr("\n".join(addresses))

    def addresses(self) -> list[str]:
        return notification_urls(self.urls)


def notification_urls(value: SecretStr | None) -> list[str]:
    """The Apprise URLs of the setting, in order, each once."""
    if value is None:
        return []
    from shijhon.notifications import split_urls

    return split_urls(value.get_secret_value())


class Settings(BaseSettings):
    # Validation errors never repeat the input: it holds passwords, tokens and add-on URLs.
    model_config = SettingsConfigDict(
        env_prefix="SHIJHON_",
        env_nested_delimiter="__",
        extra="forbid",
        hide_input_in_errors=True,
        # An empty variable (Compose's ${VAR:-}) sets nothing.
        env_ignore_empty=True,
    )
    # Which settings the environment set (section -> key -> the variable), filled by
    # load_settings: the dashboard shows them locked (they win over its values).
    _from_environment: dict[str, dict[str, str]] = PrivateAttr(default_factory=dict)

    @property
    def from_environment(self) -> dict[str, dict[str, str]]:
        return self._from_environment

    state_dir: Path = Path("var")
    # Before a start upgrades the database's schema: a checked copy of it in
    # state_dir/snapshots (store/backup.py). When it cannot be written, the upgrade runs
    # without one and the dashboard and the notifications say so (store/skipped.py); off,
    # the upgrade runs without one and nothing is said.
    upgrade_snapshots: bool = True
    log_level: Literal[
        "CRITICAL", "FATAL", "ERROR", "WARN", "WARNING", "INFO", "DEBUG", "NOTSET"
    ] = "INFO"
    # Loggers logged at debug level whatever ``log_level`` says, e.g. ["shijhon.covers"]
    # (one line per catalog cover request: sizes, cache, times).
    log_debug: list[str] = Field(default_factory=list)
    server: ServerSettings = Field(default_factory=ServerSettings)
    agents: AgentSettings = Field(default_factory=AgentSettings)
    playlists: PlaylistSettings = Field(default_factory=PlaylistSettings)
    navidrome: NavidromeSettings = Field(default_factory=NavidromeSettings)
    placeholders: PlaceholderSettings = Field(default_factory=PlaceholderSettings)
    music_imports: MusicImportSettings = Field(default_factory=MusicImportSettings)
    delivery: DeliverySettings = Field(default_factory=DeliverySettings)
    catalog: CatalogSettings = Field(default_factory=CatalogSettings)
    search: SearchSettings = Field(default_factory=SearchSettings)
    fill: FillSettings = Field(default_factory=FillSettings)
    cleanup: CleanupSettings = Field(default_factory=CleanupSettings)
    audiomuse: AudioMuseSettings = Field(default_factory=AudioMuseSettings)
    listenbrainz: ListenBrainzSettings = Field(default_factory=ListenBrainzSettings)
    notifications: NotificationSettings = Field(default_factory=NotificationSettings)
    # Audio add-ons in the order they are tried. When given (even empty), the configuration
    # owns the list: at startup add-ons are added, updated and ordered to match it, and
    # stored ones it no longer names are disabled. Not given: the stored list is kept.
    addons: list[AddonSettings] | None = None

    @field_validator("log_level", mode="before")
    @classmethod
    def _log_level(cls, value: Any) -> Any:
        return value.strip().upper() if isinstance(value, str) else value

    @model_validator(mode="after")
    def _check(self) -> Settings:
        folder = PurePosixPath(self.placeholders.folder)
        if not self.placeholders.folder or folder.is_absolute():
            raise ValueError("placeholders.folder must be a relative folder name")
        if ".." in folder.parts:
            raise ValueError("placeholders.folder must stay inside the library")
        if not folder.parts:  # ".": placeholders would lie among the owned music
            raise ValueError("placeholders.folder must be a folder of its own in the library")
        # As its parts ("./x", "x/" and "x//y" are "x" and "x/y"): what is a placeholder is
        # told by this prefix of its library path.
        self.placeholders.folder = "/".join(folder.parts)
        imports_folder = PurePosixPath(self.music_imports.folder)
        if (
            folder == imports_folder
            or folder in imports_folder.parents
            or imports_folder in folder.parents
        ):
            raise ValueError("Music imports and disposable catalog files need separate folders")
        if self.music_imports.enabled and self.navidrome.library_path is None:
            raise ValueError(
                "Music imports need navidrome.library_path and a writable imports folder"
            )
        if self.addons is not None:
            names = [addon.name for addon in self.addons]
            if len(set(names)) != len(names):
                raise ValueError("addons: every add-on needs its own name")
        return self

    @property
    def database_path(self) -> Path:
        return self.state_dir / "shijhon.sqlite3"


@functools.cache
def _settings_class(catalog: type[CatalogSettings]) -> type[Settings]:
    """``Settings`` whose catalog section also has an adapter's settings."""
    if catalog is CatalogSettings:
        return Settings
    model: type[Settings] = create_model(
        "Settings", __base__=Settings, catalog=(catalog, Field(default_factory=catalog))
    )
    return model


def settings_class(kind: str) -> type[Settings]:
    return _settings_class(catalog_settings(kind))


def forget_adapters() -> None:
    """The adapters changed (``plugin.register``): their settings classes are made anew."""
    _with_adapter.cache_clear()
    _settings_class.cache_clear()


class _AnyCatalog(CatalogSettings):
    """The section as first read: whatever it holds is kept (the adapter is not known yet)."""

    model_config = ConfigDict(extra="allow")


class _FirstRead(Settings):
    catalog: _AnyCatalog = Field(default_factory=_AnyCatalog)


def _own_keys_only(data: dict[str, Any]) -> dict[str, Any]:
    """The file without its catalog adapter's settings (they are another kind's than the
    one in use, or the file names no kind)."""
    section = data.get("catalog")
    if not isinstance(section, dict):
        return data
    kept = {key: value for key, value in section.items() if key in CORE_CATALOG_KEYS}
    return {**data, "catalog": kept}


def load_settings(config_file: Path | None = None, **overrides: Any) -> Settings:
    """Load settings from ``config_file`` (TOML), the environment and ``overrides``. The
    catalog's kind is read first: its adapter's settings are part of ``[catalog]``.

    An adapter's settings belong to the kind they were written for: the file's to the kind
    the file names (when the environment or ``overrides`` name another, they are not read),
    the environment's to the configured kind. Adapter settings in a file that names no
    kind belong to no adapter: they are not read.

    The file is read once: whose its settings are and what they are come from that one
    reading (a file changed meanwhile cannot hand one kind's settings to another)."""
    file: dict[str, Any] = {}
    if config_file is not None:
        with config_file.expanduser().open("rb") as stream:
            file = tomllib.load(stream)

    def read(model: type[Settings], data: dict[str, Any]) -> Settings:
        class _Settings(model):  # type: ignore[valid-type, misc]
            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                dotenv_settings: PydanticBaseSettingsSource,
                file_secret_settings: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                sources: list[PydanticBaseSettingsSource] = [init_settings, env_settings]
                if config_file is not None:
                    sources.append(InitSettingsSource(settings_cls, copy.deepcopy(data)))
                return tuple(sources)

        return model.model_validate(_Settings(**overrides).model_dump())

    first = read(_FirstRead, file)
    kind = first.catalog.kind
    model = settings_class(kind)
    section = file.get("catalog")
    named = section.get("kind") if isinstance(section, dict) else None
    # The file's adapter settings are the kind's the file names.
    theirs = kind != plugin.NONE and named == kind
    settings = read(model, file if theirs else _own_keys_only(file))
    environment = _environment(model, overrides)
    from_env = environment.get("catalog", {})
    # A choice (e.g. where a token comes from) is one choice: one given by the environment
    # replaces the file's.
    given = overrides.get("catalog")
    kept = set(from_env) | (set(given) if isinstance(given, dict) else set())
    cleared = {
        key: None
        for group in one_choices(kind)
        if from_env.keys() & set(group)
        for key in group
        if key not in kept
    }
    if cleared:
        settings = settings.model_copy(
            update={"catalog": settings.catalog.model_copy(update=cleared)}
        )
    settings._from_environment = environment
    return settings


def _environment(model: type[Settings], overrides: dict[str, Any]) -> dict[str, dict[str, str]]:
    """The section settings the environment set and ``overrides`` did not (they win), each
    with the variable that set it - read the way the settings read it: any letter case, or
    a whole section as JSON. The variable as it is named in the environment."""
    values = EnvSettingsSource(model)()
    names = {name.lower(): name for name in os.environ}
    found: dict[str, dict[str, str]] = {}
    for section, keys in values.items():
        given = overrides.get(section)
        if section == "addons" and given is None:  # the whole list (JSON)
            found["addons"] = {"list": names.get("shijhon_addons", "SHIJHON_ADDONS")}
            continue
        if not isinstance(keys, dict) or (given is not None and not isinstance(given, dict)):
            continue
        for key in keys:
            if isinstance(given, dict) and key in given:
                continue
            found.setdefault(section, {})[key] = _variable(names, section, key)
    return found


def _variable(names: dict[str, str], section: str, key: str) -> str:
    """The variable that set ``section.key``, as it is named in the environment."""
    exact = names.get(f"shijhon_{section}__{key}")
    if exact is not None:
        return exact
    nested = sorted(
        name for low, name in names.items() if low.startswith(f"shijhon_{section}__{key}__")
    )
    if nested:  # a mapping given item by item
        return nested[0] if len(nested) == 1 else f"{nested[0]} (and {len(nested) - 1} more)"
    whole = names.get(f"shijhon_{section}")
    return f"{whole} (JSON)" if whole else f"SHIJHON_{section.upper()}__{key.upper()}"

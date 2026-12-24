"""Application assembly: settings in, one ASGI app out."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import traceback
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any
from urllib.parse import quote, urlsplit

import aiosqlite
import anyio
import anyio.abc
import anyio.to_thread

from shijhon.access import AccessService, Principal
from shijhon.agents.app import Agents
from shijhon.agents.library import LibraryAdditions
from shijhon.artist_lists.files import LibraryFiles
from shijhon.artist_lists.repair import ArtistLists
from shijhon.artist_lists.sources import Sources
from shijhon.artist_pictures import ArtistPictures
from shijhon.audiomuse import AudioMuse, AudioMuseClient
from shijhon.backups.control import Control
from shijhon.catalog.addon import AddonCatalog, AddonCatalogs
from shijhon.catalog.artwork import ArtworkCache, ArtworkIndex
from shijhon.catalog.base import Catalog
from shijhon.catalog.base import scope as catalog_scope
from shijhon.catalog.cache import CachedCatalog
from shijhon.catalog.model import Twins
from shijhon.catalog.paced import PacedCatalog, PacedReleases
from shijhon.catalog.setup import artist_list_catalogs, build_catalog
from shijhon.cleanup import Cleanup, OldIds
from shijhon.collection.contracts import CollectionError
from shijhon.collection.gates import MusicGate
from shijhon.collection.history import History
from shijhon.collection.native import NativeVisibility
from shijhon.collection.origins import Origins
from shijhon.collection.query_index import QueryIndex
from shijhon.collection.reader import CallerLibrary, ServiceLibrary, SourceRefresh
from shijhon.collection.reasons import Reasons
from shijhon.collection.service import Collection
from shijhon.collection.visibility import Visibility
from shijhon.collection.written import Written
from shijhon.config import Settings
from shijhon.dashboard.app import Dashboard
from shijhon.dashboard.core import PATH as DASHBOARD_PATH
from shijhon.dashboard.core import printable
from shijhon.dashboard.live import addon_limits, ahead_wait
from shijhon.dashboard.saved import (
    CONFIGURATION,
    Locked,
    SavedSettings,
    effective,
    hidden_by_environment,
    locked_keys,
    out_of_place,
    token_withheld,
    withheld,
)
from shijhon.dashboard.sections import NAMING, fields_of, rename_writes
from shijhon.delivery import inprocess
from shijhon.delivery.ahead import AheadGate
from shijhon.delivery.bulk import BulkAcquisition
from shijhon.delivery.converting import Conversions
from shijhon.delivery.dash import Dash, ffmpeg_path, ffprobe_path
from shijhon.delivery.download_first import DownloadFirst
from shijhon.delivery.expiry import DeliveredAudio
from shijhon.delivery.intercept import Interceptor
from shijhon.delivery.lengths import OnePiece
from shijhon.delivery.limits import UserLimits
from shijhon.delivery.listening import Listening
from shijhon.delivery.netpolicy import Reach, Resolver, system_resolver
from shijhon.delivery.playback import Deliverer
from shijhon.delivery.plays import PlaybackSettings
from shijhon.delivery.quality_gate import Minimums, QualityGate
from shijhon.delivery.retain import Retention
from shijhon.delivery.sources import SourceRegistry
from shijhon.delivery.warm import WarmAhead
from shijhon.demo import ADDRESS as DEMO_ADDRESS
from shijhon.demo.addon import DemoAddon
from shijhon.downloads import Preparation
from shijhon.fill.fills import Fills
from shijhon.fill.library_pass import LibraryPass
from shijhon.fill.refresh import Refresh
from shijhon.fill.replacements import Replacements, first_reply
from shijhon.fill.track_lists import TrackLists
from shijhon.health import Report, health_path
from shijhon.matching.matcher import Matcher
from shijhon.music_imports import AssetResolver, ImportError, ImportLimits, MusicImports
from shijhon.music_imports.catalog_audio import CatalogSongAudio
from shijhon.music_imports.catalog_route import CatalogRoute
from shijhon.music_imports.lists import ImportLists
from shijhon.music_imports.removal import ImportRemovals
from shijhon.music_imports.upgrade import AfterPlay
from shijhon.navidrome.album_rule import AlbumGrouping
from shijhon.navidrome.checks import PlaceholderWrites, StartupChecks
from shijhon.navidrome.client import NavidromeService, segment
from shijhon.navidrome.scans import ScanCoordinator
from shijhon.navidrome.usage import configured
from shijhon.new_releases import NewReleases, NotSignedIn, Read, Unavailable
from shijhon.notifications import Notices
from shijhon.placeholders.backing import OwnedRecordings
from shijhon.placeholders.credits import CreditRepair, catalog_credits
from shijhon.placeholders.daily_cap import ROLE_SECONDS, DailyCap, installation
from shijhon.placeholders.engine import PlaceholderEngine
from shijhon.placeholders.layout import Layout
from shijhon.placeholders.silence import SilenceMaker
from shijhon.playlists.listenbrainz import ListenBrainz
from shijhon.playlists.model import PlaylistError, UpstreamUnavailable
from shijhon.playlists.service import Playlists
from shijhon.playlists.similar import Similarity
from shijhon.proxy.app import Handler, ProxyApp
from shijhon.proxy.apps import ConnectedApps
from shijhon.proxy.auth import CredentialChecker
from shijhon.proxy.forwarding import Forwarding, learn_user_header
from shijhon.proxy.params import RestCall
from shijhon.proxy.prefix import mounted, outside_prefix, under_prefix
from shijhon.proxy.upstream import Receive, Scope, Send, Upstream
from shijhon.quality import Minimum
from shijhon.readiness import Readiness
from shijhon.store import Store, skipped
from shijhon.store.writer import WriterLock
from shijhon.taste import Steering, Taste, TasteLogs, TasteProfiles
from shijhon.taste.account import account_error
from shijhon.views.additions import CatalogAdditions
from shijhon.views.bursts import Bursts
from shijhon.views.catalog_ids import CatalogIds
from shijhon.views.collection_requests import CollectionRequests, CollectionRestorer
from shijhon.views.commits import COMMITS, Commits
from shijhon.views.complete import LISTS, CompleteAlbums
from shijhon.views.complete import VIEWS as ALBUM_VIEWS
from shijhon.views.covers import CoverPrefetch, CoverSizes
from shijhon.views.discographies import Discographies
from shijhon.views.ids import CatalogId
from shijhon.views.library_artists import LibraryArtists
from shijhon.views.native_collection_requests import NativeCollectionRequests
from shijhon.views.newest import METHODS as NEWEST
from shijhon.views.newest import NewestReleases
from shijhon.views.now_playing import NowPlaying
from shijhon.views.radio import CallerKeys, Radio
from shijhon.views.real_audio import RealAudio, RealAudioAccounts
from shijhon.views.removed import RemovedViews
from shijhon.views.reports import REPORTS, Reports
from shijhon.views.shown import ShownArtists
from shijhon.views.upcoming import UpcomingSongs
from shijhon.views.virtual import VirtualViews

log = logging.getLogger(__name__)
CLOSE_SECONDS = 10.0  # the longest the shutdown waits for one thing it closes
RESTART_AFTER = 0.5  # seconds after "Restart Shijhon": its answer reaches the browser first
RESTART_WRITE_WAIT = 30.0  # ... and the longest it waits for a library write under way
HEALTH_WAIT = 6.0  # /health waits this long for the check (its own deadline is 5 s)
REPORT_SECONDS = 60.0  # a failing kind of background work is an error in the log this often


@dataclass
class Services:
    """Everything that needs the database or Navidrome; built at startup."""

    store: Store
    navidrome: NavidromeService
    scans: ScanCoordinator
    engine: PlaceholderEngine
    sources: SourceRegistry
    deliverer: Deliverer
    download_first: DownloadFirst
    interceptor: Interceptor
    catalog: Catalog | None = None
    views: VirtualViews | None = None
    commits: Commits | None = None
    additions: CatalogAdditions | None = None
    fills: Fills | None = None
    library_pass: LibraryPass | None = None
    refresh: Refresh | None = None  # "refresh from the current catalog"
    cleanup: Cleanup | None = None  # unused releases taken out again
    old_ids: OldIds | None = None  # ... and added back by a use of their old IDs
    removed: RemovedViews | None = None  # ... whose views write nothing
    playlists: Playlists | None = None
    downloads: Preparation | None = None
    collection: Collection | None = None
    collection_refresh: SourceRefresh | None = None
    # Accepted actions recorded as their accounts' activity (apps', agents' additions).
    collection_requests: CollectionRequests | None = None
    reasons: Reasons | None = None
    written: Written | None = None
    music_imports: MusicImports | None = None
    grouping: AlbumGrouping | None = None  # the library's album grouping
    music_import_removals: ImportRemovals | None = None
    music_imports_problem: str = ""
    quality: Minimums | None = None  # each person's minimum audio quality
    artist_pictures: ArtistPictures | None = None  # pictures for artists without one
    artist_lists: ArtistLists | None = None  # each artist of files naming several in one text
    notices: Notices | None = None  # notifications of states that need a person
    backups: Control | None = None  # the backup job's channel: a pause, its outcome
    new_releases: NewReleases | None = None  # new releases of the artists accounts follow
    taste: Taste | None = None  # each person's listening logs, steering and profile
    radio: Radio | None = None  # similar songs and artists
    listenbrainz: ListenBrainz | None = None  # songs and artists listened together
    daily_cap: DailyCap | None = None  # how many releases an account may add in a day
    # Catalog releases added to accounts' libraries on request (agents, Collection).
    library_additions: LibraryAdditions | None = None


class ShijhonApp:
    """The ASGI application: lifespan management around the proxy."""

    def __init__(
        self,
        settings: Settings,
        handlers: dict[str, Handler] | None = None,
        *,
        resolver: Resolver = system_resolver,
        catalog: Catalog | None = None,
    ) -> None:
        self.configured = settings  # the configuration file, the environment, the defaults
        # The dashboard's settings the environment sets: they win over saved values.
        self.locked: Locked = locked_keys(settings)
        self.settings = settings  # at startup: with the values saved in the dashboard
        # Names resolved as ``resolver`` does, and the add-ons this Shijhon serves itself.
        self.resolver = inprocess.Served(resolver)
        self._catalog = catalog  # given by tests; otherwise built from the settings
        self.upstream = Upstream(
            settings.navidrome.url,
            timeout=settings.navidrome.timeout_seconds,
            socket=settings.navidrome.socket,
        )
        self.checker = CredentialChecker(
            self.upstream,
            ttl=settings.server.credential_cache_seconds,
            proxy_user_header=settings.server.reverse_proxy_user_header,
            timeout=settings.navidrome.timeout_seconds,
        )
        # Who the client is, for Navidrome and the dashboard's sign-in limit.
        self.forwarding = Forwarding(
            settings.server.trusted_proxies,
            settings.server.reverse_proxy_user_header,
            user_auth=settings.server.reverse_proxy_auth,
        )
        # The path Shijhon is reached under at its public address ([server] path_prefix):
        # taken off every request where it comes in (``__call__``), so that everything
        # behind works on the same paths as at the root.
        self.prefix = settings.server.path_prefix
        self.proxy = ProxyApp(
            self.upstream,
            self.checker,
            max_parsed_body=settings.server.max_parsed_body_bytes,
            handlers=handlers,
            forwarding=self.forwarding,
            prefix=self.prefix,
            navidrome_prefix=urlsplit(settings.navidrome.url).path,
        )
        # The apps seen in requests, for Diagnostics (it only informs: no answer depends on
        # it).
        self.apps = ConnectedApps()
        self.proxy.apps = self.apps
        self.services: Services | None = None
        # Whether apps can use the library (``/health``, Diagnostics); set by startup.
        self.readiness: Readiness | None = None
        self.agents: Agents | None = None
        self.dashboard: Dashboard = Dashboard(self, resolver=self.resolver)
        # The demo catalog: an add-on served inside this process at its own address, which
        # a new installation's Add-ons page shows as the first add-on to add.
        self.demo = DemoAddon(resolver=resolver)
        if settings.server.dashboard:
            self.proxy.mounts[DASHBOARD_PATH] = self.dashboard
        self.loop: asyncio.AbstractEventLoop | None = None
        self._background: anyio.abc.TaskGroup | None = None
        # What startup opened, closed by shutdown in the reverse order (also after a startup
        # that failed half way).
        self._opened: list[Callable[[], Awaitable[None]]] = []
        self._reported: dict[str, float] = {}  # background work -> its last error line
        # The dashboard's "Restart Shijhon": what stops the server so that the process exits
        # and is started again by whatever runs it (set by ``shijhon serve`` where something
        # does; None: nothing would start it again, and the dashboard does not offer it).
        self.restarter: Callable[[], object] | None = None  # (False: not begun)
        self.restarting = False  # asked for, and under way
        self.stopping: Callable[[], bool] | None = None  # the server was told to stop
        self._lock: Callable[[], Awaitable[None]] | None = None  # the writer lock's close
        # Why the next start would not bring Shijhon back (the configuration as it is now;
        # also set by ``shijhon serve``): asked before a restart stops anything.
        self.restart_check: Callable[[], str | None] | None = None

    async def startup(self) -> None:
        self.loop = asyncio.get_running_loop()  # lets tests and tools schedule work on it
        # One process writes the library: a second service on this state is refused, as is
        # a command that writes it while this one runs. Before anything
        # else is opened - and without the lock, nothing is: a state folder that cannot
        # hold one fails the start (AlreadyRunning and OSError alike).
        writer = WriterLock(self.configured.database_path)
        try:
            writer.acquire()
        except OSError as exc:
            raise RuntimeError(
                f"the state folder cannot hold Shijhon's lock ({writer.path}:"
                f" {exc.strerror or type(exc).__name__}): not started - nothing would keep"
                " a second Shijhon process from writing the library beside this one"
            ) from None
        self._opened.append(writer.aclose)
        self._lock = writer.aclose
        self.dashboard.listen()
        store = await Store.open(
            self.configured.database_path, snapshot=self.configured.upgrade_snapshots
        )
        self._opened.append(store.close)
        # Values saved in the dashboard win over the file; the environment wins over
        # them.
        saved = SavedSettings(store)
        values = await saved.all()
        settings, problems = effective(self.configured, values, locked=self.locked, startup=True)
        for name in hidden_by_environment(values, self.locked, self.configured):
            log.info("dashboard: the saved %s is not in use: the environment sets it", name)
        for section, reason in problems.items():
            log.warning(
                "dashboard: the saved %s settings are not in use (the configuration's are): %s",
                section,
                reason,
            )
        labels = {f.key: f.meta.label.lower() for f in fields_of("catalog", settings.catalog.kind)}
        for key, address in withheld(self.configured.catalog, settings.catalog):
            log.warning(
                "catalog: not sent: the configuration's %s (the %s saved in the dashboard"
                " is on another host)",
                labels[key],
                labels[address],
            )
        for key, address in out_of_place(self.configured, values, self.locked):
            log.warning(
                "catalog: not in use: the %s saved in the dashboard (it was saved for another"
                " %s; enter it again on the Catalog page if this one needs it - or, when the"
                " catalog cannot be connected without it, set it in the configuration)",
                labels.get(key, key),
                labels.get(address, address),
            )
        self.settings = settings
        navidrome = NavidromeService(
            settings.navidrome.url,
            settings.navidrome.user,
            settings.navidrome.service_password(),
            client_name=settings.navidrome.client_name,
            library_id=settings.navidrome.library_id,
            timeout=settings.navidrome.timeout_seconds,
            socket=settings.navidrome.socket,
        )
        self._opened.append(navidrome.aclose)
        if settings.navidrome.library_path is None:
            raise RuntimeError("navidrome.library_path must point at the library root")
        scans = ScanCoordinator(navidrome)
        # Recordings the owner has on other albums back placeholders and catalog plays.
        recordings = OwnedRecordings(
            navidrome,
            store,
            library_id=settings.navidrome.library_id,
            placeholder_folder=settings.placeholders.folder,
        )
        # Placeholders are written only while Navidrome keeps missing files.
        writes = PlaceholderWrites(navidrome, stated=settings.navidrome.purge_missing)
        engine = PlaceholderEngine(
            layout=Layout(settings.navidrome.library_path, settings.placeholders.folder),
            navidrome=navidrome,
            scans=scans,
            silence=SilenceMaker(),
            store=store,
            backing=recordings,
            writes_refused=writes.refused,
        )
        # Music is added, and owned albums completed, under the library's album grouping.
        grouping = AlbumGrouping(navidrome, store)
        engine.grouping = grouping
        # How many releases an account may add in a day: asked where one is written.

        async def is_admin(user_id: str) -> bool:
            user = await navidrome.native_json("GET", "user/" + quote(user_id, safe=""))
            return isinstance(user, dict) and user.get("isAdmin") is True

        engine.daily_cap = DailyCap(
            store,
            limit=settings.catalog.user_releases_per_day,
            is_admin=is_admin,
            # An answer about an account's role is never used for longer than a
            # credential check is.
            role_seconds=min(ROLE_SECONDS, settings.server.credential_cache_seconds),
        )
        await engine.daily_cap.prune()  # additions older than 24 hours are not kept
        await engine.load_removed()  # requests with old IDs of removed releases
        await engine.load_pending()  # placeholders a stop left half written
        # Albums filled from another release: uses of the old release's song IDs, and the
        # replacements a stop left to finish.
        replacements = Replacements(store, engine, navidrome, spawn=self.try_spawn)
        await replacements.load()
        checks = StartupChecks(navidrome, engine, store, writes)
        checks.fence = engine.pause
        self.spawn(checks.run)
        self.spawn(checks.keep_repairing)
        self.forwarding.learning()  # requests wait for it (briefly)
        header = partial(learn_user_header, self.forwarding, navidrome, public_prefix=self.prefix)
        if not self.try_spawn(header):
            self.forwarding.learned()
        # Notifications of states that need a person: the states kept from before are read
        # first, so that nothing found from here on is sent again.
        notices = Notices(store, settings.notifications, names=partial(account_name, navidrome))
        await notices.load()
        self.spawn(notices.run)
        # An upgrade that went on without its snapshot (this start's or an earlier one's),
        # until an administrator dismisses it: on the dashboard, and notified once.
        upgraded = await skipped.read(store)
        self.dashboard.skipped = upgraded
        notices.upgraded_without_snapshot(upgraded)
        delivery = settings.delivery
        sources = SourceRegistry(
            store,
            resolver=self.resolver,
            request_timeout=delivery.request_timeout_seconds,
            retire_after=delivery.pin_ttl_seconds,
            limits=addon_limits(delivery),  # what one add-on is sent in all
            cooldown_seconds=delivery.cooldown_seconds,
        )
        self._opened.append(sources.aclose)
        # The demo catalog, answered while an add-on in the list is at its address; its
        # manifest also before, for the Add-ons page's Add add-on.
        unserve = self.resolver.serve(
            DEMO_ADDRESS,
            self.demo.app,
            listed=partial(sources.lists, DEMO_ADDRESS),
            open=frozenset({"/manifest.json"}),
        )

        async def close_demo() -> None:
            unserve()
            await self.demo.aclose()

        self._opened.append(close_demo)
        sources.notices = notices
        if settings.addons is not None:
            # The environment's list always applies; the file's until the dashboard
            # changed the list.
            if "addons" in settings.from_environment or await saved.addons_owner() is None:
                # An add-on renamed in the dashboard takes the file's name back, and the
                # settings that named it with it, in the same transaction.
                async def renamed(conn: aiosqlite.Connection, old: str, new: str) -> None:
                    await rename_writes(
                        saved, conn, self.configured, self.locked, old, new, CONFIGURATION
                    )

                renames = await sources.sync(settings.addons, renamed=renamed)
                log.info("add-ons from the configuration: %d", len(settings.addons))
                for old, new in renames:
                    log.info(
                        "add-ons: %s takes the configuration's name %s again",
                        printable(old),
                        printable(new),
                    )
                if renames:  # (the sections that name add-ons apply as saved now)
                    values = await saved.all()
                    fresh, _ = effective(self.configured, values, locked=self.locked, startup=True)
                    for section in {section for section, _ in NAMING}:
                        setattr(settings, section, getattr(fresh, section))
                    delivery = settings.delivery
            elif differs := await sources.differs(settings.addons):
                # The owner may have edited the file since: say so where it is seen.
                log.warning(
                    "add-ons: the configuration file's [[addons]] are not applied: the list was"
                    " changed in the dashboard, which keeps its own (the file differs in: %s);"
                    " the dashboard's Add-ons page hands the list back to the file",
                    ", ".join(printable(name) for name in differs),
                )
            else:
                log.info(
                    "add-ons: the list was changed in the dashboard, so the configuration"
                    " file's list is not applied (it is the same now)"
                )
        deliverer = Deliverer(
            sources,
            PlaybackSettings(
                catalog_addon=str(getattr(settings.catalog, "addon", ""))
                if settings.catalog.kind == "addon"
                else "",
                catalog_identity=str(getattr(settings.catalog, "identity", ""))
                if settings.catalog.kind == "addon"
                else "",
                budget_seconds=delivery.budget_seconds,
                pin_ttl_seconds=delivery.pin_ttl_seconds,
                cooldown_seconds=delivery.cooldown_seconds,
                seek_timeout_seconds=delivery.seek_timeout_seconds,
                ready_checks=delivery.ready_checks,
                ready_handover_seconds=delivery.ready_handover_seconds,
                cooldown_timeouts=delivery.cooldown_timeouts,
                slow_after=delivery.slow_after,
                cooldown_errors=delivery.cooldown_errors,
                max_wait_seconds=delivery.max_wait_seconds,
                availability_timeout_seconds=delivery.availability_timeout_seconds,
                miss_hours=delivery.miss_hours,
                length_tolerance_seconds=delivery.length_tolerance_seconds,
                length_tolerance_percent=delivery.length_tolerance_percent,
                retry_skip_seconds=delivery.retry_skip_seconds,
                prepare_when_not_ready=delivery.prepare_when_not_ready,
                warm_ahead_depth=delivery.warm_ahead_depth,
                warm_ahead_budget_seconds=delivery.warm_ahead_budget_seconds,
                dash_quality_from=delivery.dash_quality_from,
                dash_quality_to=delivery.dash_quality_to,
                dash_start=delivery.dash_start,
                dash_segments_at_once=delivery.dash_segments_at_once,
            ),
            spawn=self.spawn,
        )
        # A request waits for a replacement as long as one for audio may wait
        # ([delivery] max_wait_seconds, as it is now).
        replacements.waits = lambda: deliverer.settings.max_wait_seconds
        # DASH and HLS links: joined into files (in a folder of their own; what a stop left there
        # goes, before any request).
        dash = Dash(
            settings.state_dir / "dash",
            "",
            max_bytes=delivery.dash_cache_mb * 2**20,
            spawn=self.try_spawn,  # (not while stopping: then the join fails at once)
            clock=deliverer.clock,  # (the deadlines it is given are on the deliverer's)
        )
        dash.joins_at_once = delivery.dash_joins_at_once
        if await anyio.to_thread.run_sync(dash.clear):
            log.info("startup: joined DASH audio from before removed")
        if (ffmpeg := ffmpeg_path()) is None:
            deliverer.dash_off = "ffmpeg was not found"
            log.warning(
                "DASH and HLS links of add-ons are not played: ffmpeg was not found on the PATH"
                " (direct links are not affected)"
            )
        else:
            dash.ffmpeg = ffmpeg
            dash.ffprobe = ffprobe_path(ffmpeg) or ""
            if not dash.ffprobe:
                log.warning(
                    "HLS links of add-ons are not played: ffprobe was not found beside ffmpeg"
                    " or on the PATH (DASH and direct links are not affected)"
                )
            if not delivery.dash:  # (DASH manifests only: HLS playlists are joined still)
                dash.dash_off = "turned off in the settings"
            deliverer.dash = dash
        # The fallbacks' order by measurement, kept across restarts.
        await sources.load_attempts(deliverer.clock)
        self.spawn(sources.keep_attempts)
        expiry = DeliveredAudio(
            store,
            engine,
            max_days=delivery.delivered_days,
            max_bytes=int(delivery.delivered_gb * 2**30),
            spawn=self.spawn,
        )
        limits = UserLimits(
            routings=delivery.user_routings,
            downloads=delivery.user_downloads,
            downloads_per_hour=delivery.user_downloads_per_hour,
            downloads_burst=delivery.user_download_burst,
        )
        bulk = BulkAcquisition(
            deliverer,
            downloads=delivery.bulk_downloads,
            source_downloads=delivery.addon_downloads,
            preparations=delivery.addon_preparations,
            users=delivery.user_downloads,
        )
        self._opened.append(bulk.aclose)
        download_first = DownloadFirst(
            deliverer,
            engine,
            store,
            settings.state_dir / "downloads",
            timeout_seconds=delivery.download_timeout_seconds,
            expiry=expiry,
            limits=limits,
            bulk=bulk,
        )
        # Downloads a stop left behind (before any request: none is running).
        left_over = await anyio.to_thread.run_sync(download_first.clear_left_over)
        if left_over:
            log.info("startup: %d download(s) a stop left behind removed", left_over)
        # Audio streamed in full replaces its placeholder (when the setting is on).
        retention = Retention(
            download_first.keep_streamed,
            download_first.work_dir,
            enabled=delivery.keep_streamed_audio,
            max_bytes=download_first.max_bytes,
        )
        retention.spawn = self.try_spawn
        retention.reads_on = sources.allows_downloads
        deliverer.retention = retention

        def silent_size(relative: str) -> int | None:
            """A silent placeholder's size (a FLAC file served in final form avoids it)."""
            try:
                return engine.layout.absolute(relative).stat().st_size
            except OSError:
                return None

        deliverer.silent_size = silent_size
        retention.exact = deliverer.kept_exactly
        dash.completed = retention.dash_completed
        self.spawn(retention.run)
        self.spawn(expiry.run)
        # Delivered audio from before whose length Navidrome reads as zero: in one piece.
        self.spawn(OnePiece(store, download_first).run)
        # (The add-ons too: a catalog may be one of theirs, known by its add-on's key.)
        await sources.stored()
        inner = self._catalog or build_catalog(
            settings.catalog, resolver=self.resolver, addons=sources
        )
        # Catalog covers: the artwork of items shown (also kept on disk), and resized
        # covers on disk.
        kept = settings.state_dir / "artwork" / "index.sqlite3"  # a cache, like the covers
        artwork = ArtworkIndex(path=kept, spawn=self.spawn)
        covers = (
            ArtworkCache(
                settings.state_dir / "artwork",
                max_bytes=settings.catalog.artwork_cache_mb * 2**20,
                max_age_seconds=settings.catalog.artwork_cache_days * 86400,
                spawn=self.spawn,
            )
            if settings.catalog.artwork_cache_mb > 0
            else None
        )
        catalog = (
            CachedCatalog(inner, ttl=settings.catalog.cache_seconds, index=artwork)
            if inner
            else None
        )
        if catalog is not None:
            self._opened.append(catalog.aclose)
            # A credit naming several artists is written as each of them, with the
            # catalog's artist items of the songs it listed without them.
            engine.credits = catalog_credits(catalog)
        # Placeholders written with a joined credit before: rewritten with each artist.
        repair = CreditRepair(
            engine, store, catalog=catalog.key if catalog else None, stopping=self._stopping
        )
        self.spawn(repair.run)
        # Library artists Navidrome has no picture for: the catalog artist's, set in Navidrome.
        pictures = ArtistPictures(
            navidrome,
            catalog,
            store,
            enabled=settings.catalog.artist_pictures,
            stopping=self._stopping,
        )
        pictures.fence = engine.pause  # (an upload and its record span both databases)
        self.spawn(pictures.run)
        listening = Listening(memory_seconds=delivery.prefetch_memory_seconds)

        # The song a client says it plays never waits behind the user's fetches.
        # ... and its add-on requests under way go first at the add-ons' limits.
        def playing_now(user: str, key: str) -> None:
            download_first.promote(user, key)
            deliverer.promote(key)

        listening.on_current = playing_now
        download_first.current = lambda user, key: listening.current_for(user) == key
        warm = WarmAhead(
            deliverer,
            listening,
            UpcomingSongs(store, catalog),
            delay_seconds=delivery.warm_ahead_delay_seconds,
            jobs=delivery.warm_ahead_jobs,
        )
        ahead = AheadGate(
            listening,
            window_seconds=delivery.ahead_window_seconds,
            # A fetch ahead waits for its turn while its routing still fits the wait cap.
            wait_seconds=ahead_wait(delivery.budget_seconds, delivery.max_wait_seconds),
        )
        # Each person's minimum audio quality: files below it play from the add-ons and stand
        # in for no catalog song (never for an account that gets real audio only).
        minimums = Minimums(store, navidrome, default=delivery.quality_default)
        quality = QualityGate(
            minimums,
            navidrome,
            library_id=settings.navidrome.library_id,
            exempt=RealAudioAccounts(settings.placeholders.real_audio_accounts).named,
        )
        download_first.stands_in = quality.stands_in
        interceptor = Interceptor(
            store,
            deliverer,
            download_first,
            navidrome,
            self.upstream,
            warm=warm,
            ahead=ahead,
            recordings=recordings,
            limits=limits,
            quality=quality,
            conversions=Conversions(navidrome, limit=delivery.stream_conversions),
        )
        self.proxy.handlers.update(interceptor.handlers())
        self.proxy.path_interceptors["/share/"] = interceptor.share
        # A play from the add-ons as it is, in "now playing" (placeholders only).
        self.proxy.handlers["getNowPlaying"] = NowPlaying(store, self.upstream, interceptor).wrap(
            self.proxy.handlers.get("getNowPlaying")
        )
        library_artists = LibraryArtists(
            navidrome, library_id=settings.navidrome.library_id, spawn=self.spawn
        )
        twins = Twins(settings.catalog.twins)
        # The catalog artists clients were shown, by name (getTopSongs names artists).
        shown = ShownArtists()
        views = VirtualViews(
            catalog,
            store,
            self.checker,
            library_artists=library_artists,
            twins=twins,
            artwork=artwork,
            covers=covers,
            shown=shown,
        )
        commits = Commits(
            catalog,
            engine,
            navidrome,
            views.materialized,
            artwork_size=settings.catalog.artwork_size,
            jukebox_enabled=interceptor.jukebox_enabled,
            server=lambda: self.checker.server,
            play=interceptor.catalog_play,
            begin=interceptor.begin,
            arriving=interceptor.arriving,
            committed=library_artists.forget,
        )
        views.sizes = CoverSizes(settings.catalog.cover_sizes)
        prefetch = (
            CoverPrefetch(
                covers,
                catalog,
                artwork,
                views.sizes,
                items=settings.catalog.prefetch_covers,
                parallel=settings.catalog.prefetch_parallel,
                burst_pages=settings.catalog.prefetch_burst_pages,
                burst_seconds=settings.catalog.prefetch_burst_seconds,
                spawn=self.spawn,
            )
            if covers is not None and catalog is not None
            else None
        )
        views.prefetch = prefetch
        virtual = views.handlers()
        self.proxy.handlers.update(virtual)
        # Catalog IDs in methods without a handler of their own.
        catalog_ids = CatalogIds(
            views.materialized,
            catalog,
            library_artists=library_artists,
            server=lambda: self.checker.server,
        )
        views.native = catalog_ids.native
        self.proxy.fallback = catalog_ids.handle
        search = settings.search
        discographies = Discographies(
            store,
            max_age_seconds=search.discography_max_age_days * 86400,
            radio_max_age_seconds=search.radio_max_age_days * 86400,
        )
        additions = CatalogAdditions(
            catalog,
            store,
            self.upstream,
            navidrome=navidrome,
            min_query_length=search.min_query_length,
            budget_seconds=search.budget_seconds,
            artist_pages=search.artist_pages,
            library_id=settings.navidrome.library_id,
            spawn=self.spawn,
            cache_seconds=settings.catalog.cache_seconds,
            library_artists=library_artists,
            discographies=discographies,
            artist_sync=Bursts(search.artist_sync_pages, search.artist_sync_seconds),
            search_guard=Bursts(
                search.guard_searches,
                search.guard_window_seconds,
                pause_seconds=search.guard_pause_seconds,
            ),
            # Song-only searches have their own, tight enough that a client's burst of
            # per-track lookups trips it at once.
            song_search_guard=Bursts(
                search.song_burst_searches,
                search.song_burst_seconds,
                pause_seconds=search.song_burst_pause_seconds,
            ),
            # ... and song-only searches sent one at a time: the search guard's settings.
            song_rate_guard=Bursts(
                search.guard_searches,
                search.guard_window_seconds,
                pause_seconds=search.guard_pause_seconds,
            ),
            twins=twins,
            artwork=artwork,
            song_only_additions=search.song_only_additions,
            song_settle_seconds=search.song_settle_seconds,
            # Top songs of artists not in the library: a client asking for many has
            # the artist pages' sync settings, counted apart.
            top_sync=Bursts(search.artist_sync_pages, search.artist_sync_seconds),
            shown=shown,
            server=lambda: self.checker.server,
        )
        additions.prefetch = prefetch
        self.proxy.handlers.update(
            additions.handlers(
                get_artist=virtual["getArtist"],
                ids=catalog_ids.handle,
                get_directory=virtual["getMusicDirectory"],
            )
        )
        # The newest albums of an account that follows artists begin with their new
        # releases (before the lists' complete counts below, which wrap it).
        newest = NewestReleases(additions, AccessService(navidrome), self.upstream)
        for method in NEWEST if catalog is not None else ():
            self.proxy.handlers[method] = newest.wrap(
                self.proxy.handlers.get(method, self.proxy.fallback)
            )
        # Radio from library and catalog items: their similar songs and artists, from
        # Last.fm and ListenBrainz (once playlists are there, below).
        radio = Radio(
            catalog,
            additions,
            enabled=search.radio,
            varied=search.radio_varied_picks,
            native=catalog_ids.native,
            shown=shown,
            # A client asking for many lists has the artist pages' sync settings, counted
            # apart.
            sync=Bursts(search.artist_sync_pages, search.artist_sync_seconds),
            spawn=self.spawn,
            server=lambda: self.checker.server,
        )
        self.proxy.handlers.update(radio.handlers(ids=catalog_ids.handle))
        views.similar = radio.similar_artists
        for method in ("getArtistInfo", "getArtistInfo2"):  # ... and a library artist's
            self.proxy.handlers[method] = radio.artist_info(self.proxy.handlers.get(method))
        fills: Fills | None = None
        library_pass: LibraryPass | None = None
        background: PacedCatalog | None = None  # (the catalog at the background pace)
        if catalog is not None and settings.fill.enabled:
            fill = settings.fill
            fills = Fills(
                store,
                navidrome,
                engine,
                Matcher(catalog, twins=twins),
                scope=catalog_scope(catalog),
                budget_seconds=fill.open_budget_seconds,
                retry_seconds=fill.retry_hours * 3600,
                spawn=self.spawn,
                syncs=Bursts(fill.sync_albums, fill.sync_seconds),
                pause_seconds=fill.background_pause_seconds,
                replacements=replacements,
            )
            self.spawn(replacements.run)
            # Owned albums shown complete from their first view, filled on first use.
            albums = CompleteAlbums(fills, self.upstream, library_artists=library_artists)
            for method in ALBUM_VIEWS:  # (the album's page, and its directory)
                self.proxy.handlers[method] = albums.wrap(self.proxy.handlers.get(method))
            for method in LISTS if fill.complete_lists else ():  # ... also in lists
                listed = self.proxy.handlers.get(method, self.proxy.fallback)
                self.proxy.handlers[method] = albums.wrap_list(method, listed)
            commits.owned = fills
            catalog_ids.owner = fills.opened_by
            views.owner, views.exact = fills.owner, fills.exact
            views.album_of = navidrome.album
            additions.exposed = fills.exposed
            additions.unsettled = fills.unsettled
            additions.excluded = fills.excluded
            additions.completing = fills.completing
            additions.not_completed = fills.not_completed
            # The background check has a small cache of its own: its thousands of lookups
            # must not push listeners' answers out of the shared one.
            own = CachedCatalog(
                catalog.inner, ttl=settings.catalog.cache_seconds, maxsize=64, remember=0
            )
            background = PacedCatalog(own, fill.pass_requests_per_second)
            library_pass = LibraryPass(
                fills,
                navidrome,
                Matcher(background, twins=twins),
                start_seconds=fill.pass_start_seconds,
                interval_seconds=fill.pass_interval_hours * 3600,
                pause_seconds=fill.background_pause_seconds,
                # Added releases' track lists, read again past the caches in the same pace.
                track_lists=TrackLists(
                    store,
                    Refresh(store, navidrome, engine, PacedReleases(background, catalog.inner)),
                    fills,
                    enabled=fill.refresh_track_lists,
                ),
            )
            self.spawn(library_pass.run)
        # An action (the dashboard's): the release as the catalog has it now, past its cache.
        refresh = Refresh(store, navidrome, engine, inner) if inner is not None else None
        # Unused releases taken out again ...
        clean = settings.cleanup
        if settings.navidrome.usage_export_path and settings.navidrome.database_path:
            log.warning(
                "[navidrome] usage_export_path and database_path are both set: the usage"
                " export is read, database_path is not used (remove it, and the mount)"
            )
        cleanup = Cleanup(
            engine,
            database=settings.database_path,
            usage=configured(
                settings.navidrome.usage_export_path, settings.navidrome.database_path
            ),
            mode=clean.mode,
            unused_days=clean.unused_days,
            catalog_albums=clean.catalog_albums,
            fills=clean.fills,
            filler=fills,
            writes=writes,
            changed=library_artists.forget,
            spawn=self.try_spawn,
        )
        cleanup.notices = notices
        self.spawn(cleanup.run)
        if fills is not None:  # a stand-in of a track the owner now has, by the same checks
            fills.stand_ins_out = cleanup.take_out_stand_in
        # ... by a use of their old IDs, while views, covers and plain streams of them write
        # nothing.
        old_ids = OldIds(
            engine,
            commits=commits,
            fills=fills,
            changed=library_artists.forget,
            jukebox_enabled=interceptor.jukebox_enabled,
        )
        # (First: a use of a song a release change took out never reaches the handlers.)
        self.proxy.before = first_reply(replacements, old_ids)
        interceptor.use_old_id = old_ids.use  # a stream that needs converting
        for method in COMMITS:
            self.proxy.handlers[method] = commits.wrap(method, self.proxy.handlers.get(method))
        reports = Reports(
            store, listening, enabled=lambda: deliverer.settings.warm_ahead_depth > 0,
            heard=interceptor.note_report,
        )  # fmt: skip
        for method in REPORTS:
            self.proxy.handlers[method] = reports.wrap(method, self.proxy.handlers.get(method))
        removed = RemovedViews(engine, self.upstream, views=views, artwork=artwork)
        for method in ("getAlbum", "getMusicDirectory", "getCoverArt"):
            self.proxy.handlers[method] = removed.wrap(method, self.proxy.handlers.get(method))
        self.services = Services(
            store,
            navidrome,
            scans,
            engine,
            sources,
            deliverer,
            download_first,
            interceptor,
            catalog,
            views,
            commits,
            additions,
            fills,
            library_pass,
            refresh,
            cleanup,
            old_ids,
            removed,
        )
        self.services.quality = minimums
        self.services.grouping = engine.grouping
        self.services.daily_cap = engine.daily_cap
        self.services.artist_pictures = pictures
        self.services.notices = notices
        # The backup job's channel: it pauses every write that spans the placeholder
        # folder and the two databases (``engine.pause``, the fence of the others).
        backups = Control(self.configured.state_dir, engine.pause)
        self.services.backups = backups
        self.spawn(backups.run)
        # Imports also ask the catalogs of the add-ons, as the Add-ons page has them now.
        addon_catalogs = AddonCatalogs(
            sources,
            # (The add-on the configured catalog is, by its key: none other.)
            skip=inner.addon_key if isinstance(inner, AddonCatalog) else None,
            timeout=settings.catalog.timeout_seconds,
            ttl=settings.catalog.cache_seconds,
            resolver=self.resolver,
        )
        self._opened.append(addon_catalogs.aclose)
        playlists = Playlists(
            store, navidrome, catalog, commits, settings.playlists, addons=addon_catalogs
        )
        playlists.fence = engine.pause  # (a publication spans both databases)
        self.services.playlists = playlists
        self._opened.append(playlists.aclose)
        # ListenBrainz's songs and artists listened together, for everyone: radio, discovery
        # mixes and the agents' tool (``[listenbrainz]``, changed at once on its page).
        listenbrainz = ListenBrainz(settings.listenbrainz)
        self._opened.append(listenbrainz.aclose)
        self.services.listenbrainz = listenbrainz
        playlists.history.listenbrainz = listenbrainz
        # ... and Last.fm, asked with the Last.fm key each account connected for its
        # discovery mixes.
        radio.similarity = Similarity(playlists.history)
        radio.key_of = CallerKeys(AccessService(navidrome), playlists.repo)
        self.services.radio = radio
        token_held = token_withheld(self.configured, values, locked=self.locked)
        if token_held:
            log.warning(
                "sound analysis: the token was entered for another address and is not used;"
                " enter it again on the Sound analysis page"
            )
        sound = self._sound(settings, store, token_held=token_held)
        if sound is not None:
            self._opened.append(sound.aclose)
            playlists.sound = sound
            self.spawn(sound.run)  # (its first look comes after a delay: startup is not held)
        caller_library = CallerLibrary(playlists)
        playlists.imports.library_reader = caller_library
        self._opened.append(caller_library.aclose)
        # Make the historical baseline explicit, once. Personal ownership is sticky:
        # disabling uploads or losing the writable mount never restores shared originals.
        library_id = str(settings.navidrome.library_id)
        if (
            await store.fetchone(
                "SELECT 1 FROM collection_library_policy WHERE library_id=?", [library_id]
            )
            is None
        ):
            await Origins(store).initialize_legacy(library_id)
        history = History(store)
        collection_requests = CollectionRequests(commits, self.upstream, history)
        commits.requested = collection_requests
        self.services.collection_requests = collection_requests
        # Accepted actions kept to record (large ones, preparations, favorites read).
        self.spawn(collection_requests.run)
        playlists.published = collection_requests.published
        # Each person's listening logs (plays, now playing, what Shijhon published to them),
        # recorded from apps' requests without waiting, and their steering.
        taste_logs = TasteLogs(store, library_id, stopping=self._stopping)

        async def native_song(ident: str) -> str | None:
            cid = CatalogId.parse(ident)
            if cid is None or cid.kind != "tr":
                return None
            return await commits.materialized.song(cid.ref)

        taste_logs.native = native_song
        steering = Steering(store, library_id=str(library_id))
        await steering.load()
        radio.steering = steering
        playlists.history.steering = steering
        collection_requests.taste = taste_logs
        playlists.exposures = taste_logs
        radio.exposures = taste_logs
        # Each account's favorites keep music in its Your library.
        reasons = Reasons(store, library_id, self.upstream, self.try_spawn)
        self.services.reasons = reasons
        collection_requests.reasons = reasons
        reasons.learned = collection_requests.notify
        collection = Collection(
            store,
            caller_library,
            managed_folder=settings.placeholders.folder,
            restore=CollectionRestorer(commits, caller_library, history),
        )
        self.services.collection = collection
        collection.index.asset_lookup = AssetResolver(
            store,
            library_id=library_id,
            library_path=settings.navidrome.library_path,
            imports_folder=settings.music_imports.folder,
            managed_folder=settings.placeholders.folder,
        )
        if settings.music_imports.enabled:

            async def import_minimum(owner: str) -> Minimum:
                return await minimums.minimum_for(user_id=owner)

            # An import album below its person's minimum quality: the catalog's version.
            versions = (
                CatalogRoute(Matcher(catalog, twins=twins), commits)
                if catalog is not None
                else None
            )

            async def write_gate() -> None:
                if await writes.refused(fresh=True):
                    raise ImportError(
                        "identity",
                        "Navidrome must keep missing files before imports "
                        "can be removed, restored or upgraded.",
                    )

            imports = MusicImports(
                store,
                caller_library,
                library_id=library_id,
                library_path=settings.navidrome.library_path,
                imports_folder=settings.music_imports.folder,
                managed_folder=settings.placeholders.folder,
                limits=ImportLimits(
                    **settings.music_imports.model_dump(exclude={"enabled", "folder"})
                ),
                scan=scans.scan,
                native_lookup=caller_library.imported_file,
                refresh=collection.refresh,
                native_song=caller_library.song,
                artwork=caller_library.artwork,
                minimum=import_minimum,
                catalog=versions,
                catalog_audio=CatalogSongAudio(engine),
                write_gate=write_gate,
                forget=quality.forget,
            )
            self._opened.append(imports.aclose)
            try:
                await imports.initialize()
            except (ImportError, OSError):
                self.services.music_imports_problem = (
                    "The dedicated music-import folder is unavailable. Ask the administrator "
                    "to check its mount and permissions."
                )
                log.warning("music imports unavailable: check the dedicated mount and permissions")
            else:
                imports.fence = engine.pause
                imports.grouping = engine.grouping
                self.services.music_imports = imports
                self.spawn(imports.run)
                interceptor.upgrade_after = AfterPlay(
                    imports.upgrades,
                    minimums,
                    download_first.fetch,
                    quality.forget,
                    self.try_spawn,
                )

                async def removal_admin(owner: str) -> bool:
                    connection = await playlists.connection(owner)
                    return (await playlists.client.principal(connection)).is_admin

                removals = ImportRemovals(
                    imports,
                    usage=configured(
                        settings.navidrome.usage_export_path, settings.navidrome.database_path
                    ),
                    gate=write_gate,
                    administrator=removal_admin,
                    native_absent=caller_library.imported_file_absent,
                )
                self.services.music_import_removals = removals
                self.spawn(removals.run)
        # Files naming several artists in one text: the catalogs' list of them, when the
        # text is exactly those names (library files, imports' files; placeholders: the
        # credit repair, which asks the add-on catalogs too while the setting is on).
        # (The catalog is asked by ISRC and search too: as background work, sharing the
        # background check's pace, so that together they keep to it. The catalogs asked for
        # artist lists only each have that pace of their own.)
        if background is None and catalog is not None:
            background = PacedCatalog(catalog, settings.fill.pass_requests_per_second)
        others = artist_list_catalogs(
            settings.catalog,
            per_second=settings.fill.pass_requests_per_second,
            resolver=self.resolver,
        )
        for _, paced in others:
            self._opened.append(paced.inner.aclose)
        lists_sources = Sources(store, background, addon_catalogs, others)
        if fills is not None:
            lists_sources.planned = fills.planned_release

        # New releases of the artists an account follows, for those who turned it on:
        # the daily check asks Navidrome as the account (the sign-in its dashboard saved)
        # and the catalog at the background pace.
        async def as_account(owner: str) -> Read:
            try:
                connection = await playlists.connection(owner)
            except UpstreamUnavailable:
                raise Unavailable from None
            except PlaylistError:
                raise NotSignedIn from None

            async def read(method: str, params: Sequence[tuple[str, str]]) -> dict[str, Any]:
                try:
                    return await playlists.client.call(connection, method, params)
                except PlaylistError as exc:
                    raise account_error(exc) from None

            return read

        # Each person's taste profile, computed in the background (daily, and soon after a
        # favorite, a rating or steering changed); removed with the account.
        profiles = TasteProfiles(
            store, steering, str(library_id), as_account, stopping=self._stopping
        )
        taste = Taste(store, taste_logs, steering, profiles)
        playlists.taste = taste
        self.spawn(taste_logs.run)
        self.services.taste = taste
        collection_requests.taste_changed = profiles.soon
        reasons.forgetters.append(taste)
        self.spawn(profiles.run)
        new_releases = NewReleases(
            store,
            navidrome,
            background,
            additions,
            discographies,
            as_account,
            taste=profiles,
            days=settings.catalog.new_releases_days,
            artists_per_day=settings.catalog.new_releases_artists_per_day,
            stopping=self._stopping,
        )
        await new_releases.load()
        taste.removed = new_releases.forgotten
        newest.releases = new_releases
        new_releases.missing = newest.missing
        self.services.new_releases = new_releases
        playlists.new_releases = new_releases
        self.spawn(new_releases.run)
        if settings.navidrome.library_path is not None:
            imported = self.services.music_imports
            lists = ArtistLists(
                navidrome,
                store,
                lists_sources,
                LibraryFiles(
                    settings.navidrome.library_path,
                    store,
                    navidrome,
                    scans,
                    not_in=(settings.placeholders.folder, settings.music_imports.folder),
                ),
                placeholder_folder=settings.placeholders.folder,
                imports=ImportLists(imported, navidrome) if imported is not None else None,
                engine=engine,
                enabled=settings.catalog.artist_lists,
                library=settings.catalog.artist_lists_library,
                stopping=self._stopping,
            )
            if imported is not None:
                imported.lists = lists.imports
            lists.fence = engine.pause
            self.services.artist_lists = lists
            repair.lists = lists_sources
            repair.lookups = lists.lookups
            self.spawn(lists.run)

        async def library_context(owner: str, limit: int) -> list[dict[str, str]]:
            try:
                return await collection.context_names(
                    owner, str(settings.navidrome.library_id), limit=limit
                )
            except CollectionError as exc:
                raise PlaylistError(str(exc)) from None

        playlists.library_context = library_context
        # The library index is prepared and kept current with Shijhon's service account
        # too, so that apps get their lists with nobody signing in (``SourceRefresh.run``).
        self.services.collection_refresh = SourceRefresh(
            caller_library,
            collection.refresh,
            self.try_spawn,
            service=ServiceLibrary(navidrome),
            prepared=collection.prepared,
            # Shijhon's own writes: placeholders join the lists from apps' requests, imports
            # refresh the index themselves.
            placeholder_folder=settings.placeholders.folder,
            imports_folder=settings.music_imports.folder if settings.music_imports.enabled else "",
            saved=settings.state_dir / "library-source.json",
        )
        query_index = QueryIndex(
            settings.state_dir / "collection-queries" / "native.sqlite3",
            settings.database_path,
            self.spawn,
        )
        self._opened.append(query_index.close)
        await query_index.open()
        collection.query_index = query_index
        collection_requests.query_index = query_index
        access = AccessService(navidrome)
        # A removed account's artist favorites and Navidrome's entries of them go.
        self.spawn(partial(reasons.forget_removed, access.removed))
        visibility = Visibility(
            self.upstream,
            self.checker,
            access,
            collection,
            query_index,
            token_for=caller_library.token_for,
            artist_participations=settings.navidrome.artist_participations,
            complete_albums=settings.fill.complete_lists,
        )
        visibility.dashboard = self.dashboard.path
        # Songs Shijhon wrote since the last full refresh join the library index from apps'
        # own requests, within a minute (a full refresh comes at most every five).
        written = Written(
            store,
            collection.index,
            library_id,
            self.upstream,
            self.try_spawn,
            query_index=query_index,
        )
        self.services.written = written

        async def learn(principal: Principal, call: RestCall) -> None:
            await reasons.due(principal, call)
            await written.due(principal, call)

        visibility.learn = learn
        source_refresh = self.services.collection_refresh
        visibility.source_problem = lambda: source_refresh.problem
        visibility.attach(self.proxy)
        newest.selection = visibility.selection

        async def native_verified(principal: Principal, token: str) -> None:
            """A verified native-website request: the library index's refresh when due,
            and the account's favorites, read with its own native sign-in."""
            await source_refresh.verified(principal, token)
            owner = principal.user_id
            if caller_library.has_bearer(owner):
                await reasons.due_with(owner, reasons.native(lambda: caller_library.sign_in(owner)))

        NativeVisibility(visibility, verified=native_verified, service=True).attach(self.proxy)
        self.spawn(source_refresh.run)

        async def library_usable() -> bool:
            """The library's snapshot is complete, and so are its facts in the query index
            (written after the snapshot: until then lists answer "indexing")."""
            return await collection.prepared(library_id) and await query_index.usable(library_id)

        self.readiness = Readiness(
            navidrome,
            writes,
            prepared=library_usable,
            grouping=engine.grouping,
            problem=lambda: source_refresh.problem,
            settled=lambda: self.forwarding.is_settled,
            optional=self.dashboard.capabilities,
            spawn=self.try_spawn,
        )
        NativeCollectionRequests(collection_requests, caller_library).attach(self.proxy)
        self.proxy.music_gate = MusicGate(access, settings.navidrome.library_id)
        # Accounts that get real audio only (an analyzer's): last, around every handler.
        real_audio = RealAudioAccounts(settings.placeholders.real_audio_accounts)
        if real_audio:
            RealAudio(
                real_audio,
                store,
                self.checker,
                interceptor,
                engine,
                visibility,
                self.upstream,
                library_id=library_id,
            ).attach(self.proxy)
        downloads = Preparation(store, navidrome, download_first, playlists=playlists)
        # Audio prepared on the Downloads page is recorded as activity (it keeps nothing).
        downloads.attribution = collection_requests
        self.services.downloads = downloads
        self._opened.append(downloads.aclose)
        self.dashboard.attach(store, settings, problems)
        # Catalog releases added to accounts' libraries on request: an agent's, or the
        # account's own on the Collection page.
        library_additions = LibraryAdditions(
            playlists, self.services.additions, self.services.collection_requests
        )
        self.services.library_additions = library_additions
        if settings.agents.public_url:
            # (At the public path: the issuer and the MCP resource are under it.)
            self.agents = Agents(self, playlists, settings.agents.public_url + self.prefix)
            if self.try_spawn(self.agents.run):
                with anyio.fail_after(10):
                    await self.agents.ready.wait()
        # What was asked to be added, also what a restart left unfinished.
        self.spawn(library_additions.run)
        self.spawn(playlists.run)
        self.spawn(downloads.run)
        self.spawn(collection.run)

    def _sound(
        self, settings: Settings, store: Store, *, token_held: bool = False
    ) -> AudioMuse | None:
        """The AudioMuse-AI connection when its address is set (else playlists have no sound
        analysis). Its token goes to no other place than its client."""
        section = settings.audiomuse
        if not section.url:
            return None
        client = AudioMuseClient(
            section.url,
            section.api_token(),
            server=section.server,
            reach=Reach(section.reach),
            timeout=section.timeout_seconds,
            resolver=self.resolver,
            token_withheld=token_held,
        )
        return AudioMuse(
            client,
            store,
            sync_hours=section.sync_hours,
            library_id=str(settings.navidrome.library_id),
        )

    async def shutdown(self) -> None:
        """Close what startup opened, the last opened first (the add-ons' measurements are
        written before the database closes); a step that fails or hangs (each has a time
        bound) does not keep the others open. Shielded: a canceled stop still closes."""
        closing: list[Callable[[], Awaitable[None]]] = [self.dashboard.aclose]
        closing += reversed(self._opened)
        self._opened = []
        if self.restarting:
            # A restart cuts open requests off, and a file operation that one of them left
            # in a thread may still be running. The writer's lock is kept until the process
            # is gone - it ends with it -, so that no other writer comes beside that thread.
            closing = [close for close in closing if close != self._lock]
        for close in [*closing, self.upstream.aclose]:
            with anyio.move_on_after(CLOSE_SECONDS, shield=True) as bound:
                try:
                    await close()
                except Exception as exc:
                    log.warning("shutdown: %s failed: %s", _name(close), type(exc).__name__)
            if bound.cancelled_caught:
                log.warning("shutdown: %s did not end within %gs", _name(close), CLOSE_SECONDS)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self._lifespan(receive, send)
            return
        if self.prefix and scope["type"] in ("http", "websocket"):
            # Two paths the OAuth standards put at the root of the host name the prefix
            # after their own beginning: they come as they are.
            if self.agents and scope["type"] == "http" and self.agents.well_known(scope["path"]):
                await self.agents(scope, receive, send)
                return
            inner = under_prefix(self.prefix, scope)
            if inner is None:
                await outside_prefix(self.prefix, scope, send)
                return
            scope = inner
        if scope["type"] == "http" and scope["path"] == health_path(self.configured.server):
            await self._health(scope, send)
            return
        if self.agents and scope["type"] == "http" and self.agents.owns(scope["path"]):
            await self.agents(mounted(scope, self.forwarding.from_proxy), receive, send)
            return
        await self.proxy(scope, receive, send)

    async def _health(self, scope: Scope, send: Send) -> None:
        """``/health``: whether apps can use the library, for Docker's health check, uptime
        monitors and reverse proxies. No sign-in; coarse states only (``Report.health``), no
        addresses, names or versions. 200 when apps can use the library, else 503; not in
        the access log (a monitor would fill it)."""
        head = scope["method"] == "HEAD"
        answer: dict[str, Any]
        if scope["method"] not in ("GET", "HEAD"):
            status, answer = 405, {"status": "method not allowed"}
        elif self.readiness is None:  # (startup is not done)
            status, answer = 503, {"status": "starting", "serving": True}
        else:
            # (The check has its own deadline; this one holds whatever happens in it, and
            # a failure is still Shijhon's recognized "not ready".)
            report = Report.unknown()
            try:
                with anyio.move_on_after(HEALTH_WAIT):
                    report = await self.readiness.check()
            except Exception as exc:
                log.warning("/health: the readiness check failed: %s", type(exc).__name__)
            status, answer = (200 if report.ready else 503), report.health()
        body = json.dumps(answer).encode()
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            (b"cache-control", b"no-store"),
        ]
        if status == 405:
            headers.append((b"allow", b"GET, HEAD"))
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": b"" if head else body})

    @property
    def can_restart(self) -> bool:
        """Whether a restart can be asked for: something starts Shijhon again here."""
        return self.restarter is not None

    def restart_problem(self) -> str | None:
        """Why a restart now would not bring Shijhon back where it is (None: nothing known
        against it)."""
        return self.restart_check() if self.restart_check is not None else None

    def begin_restart(self) -> bool:
        """The dashboard's "Restart Shijhon": the same orderly stop a stop signal gives;
        the process then exits, and whatever runs it starts it again (the saved settings
        apply from that start). Asked for again while one is under way: nothing more.
        False: not possible here, or not begun (Shijhon is starting or stopping)."""
        if self.restarter is None or self.restarting or self._stopping():
            return False
        self.restarting = self.try_spawn(self._restart)
        return self.restarting

    def _stopping(self) -> bool:
        return self.stopping is not None and self.stopping()

    async def _restart(self) -> None:
        """A moment for the answer to reach the browser; then a library write under way
        (new placeholders being written) ends first - but not for longer than a stop would
        give it -, and the server stops."""
        restarter = self.restarter
        try:
            await anyio.sleep(RESTART_AFTER)
            services = self.services
            with anyio.move_on_after(RESTART_WRITE_WAIT) as waited:
                if services is not None:
                    await services.engine.idle()
            if waited.cancelled_caught:
                log.warning(
                    "restart: a library write did not end within %gs; restarting (the next"
                    " start puts right what it leaves)",
                    RESTART_WRITE_WAIT,
                )
            # (A stop that came meanwhile stays a stop: no restart on top of it.)
            if self._stopping() or restarter is None or restarter() is False:
                self.restarting = False
                return
            log.info("restart: stopping at the dashboard's request")
        except BaseException:
            self.restarting = False  # (not begun after all: it can be asked for again)
            raise

    def spawn(self, work: Callable[[], Coroutine[Any, Any, None]]) -> None:
        """Start background work (warm-ahead, preparation requests) for the app's lifetime."""
        self.try_spawn(work)

    def try_spawn(self, work: Callable[[], Coroutine[Any, Any, None]]) -> bool:
        """As ``spawn``; False when the app is not running (the work is dropped). A failure
        of the work is its own: logged, it never ends the other background work."""
        if self._background is None:
            return False
        self._background.start_soon(self._contained, work, name=_name(work))
        return True

    async def _lifespan(self, receive: Receive, send: Send) -> None:
        stopping = False
        try:
            async with anyio.create_task_group() as background:
                self._background = background
                try:
                    stopping = await self._lifespan_messages(receive, send)
                finally:
                    # Background work ends with the app; shutdown runs outside this group
                    # so that canceling it cannot cancel the shutdown itself.
                    self._background = None
                    background.cancel_scope.cancel()
        finally:
            # Whatever ended the lifespan (a stop, a failed startup, an error): what startup
            # opened is closed, also while the lifespan is being canceled.
            await self.shutdown()
        if stopping:
            await send({"type": "lifespan.shutdown.complete"})

    async def _lifespan_messages(self, receive: Receive, send: Send) -> bool:
        """Handle startup; return True when shutdown is requested (False: startup failed)."""
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                try:
                    await self.startup()
                except Exception as exc:
                    log.exception("startup failed")
                    await send({"type": "lifespan.startup.failed", "message": str(exc)})
                    return False  # what it opened is closed by the lifespan
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                return True

    async def _contained(self, work: Callable[[], Coroutine[Any, Any, None]]) -> None:
        """One piece of background work: an exception ends it alone (logged by its type
        only: messages may carry an add-on's link; an error line a minute at most for each
        kind of work), never the app's other background work - the background check, the
        cleanup, expiry, fills, warm-ahead, cover prefetch. What it adds to the library
        is the installation's own work unless it says whose it is: never the person's whose
        request started it (the daily cap on adding)."""
        installation()
        try:
            await work()
        except Exception as exc:
            name, now = _name(work), time.monotonic()
            again = now - self._reported.get(name, float("-inf")) < REPORT_SECONDS
            if not again:
                if len(self._reported) > 1024:
                    self._reported.clear()
                self._reported[name] = now
            level = logging.DEBUG if again else logging.ERROR
            log.log(level, "background work %s failed: %s", name, type(exc).__name__)
            # Where, for a debug log: the frames only - never the exception's message.
            where = "".join(traceback.format_tb(exc.__traceback__))
            log.debug("background work %s failed at:\n%s", name, where)


async def account_name(navidrome: NavidromeService, user_id: str) -> str | None:
    """The account name of a Navidrome user ID (for a notification), None when unknown."""
    user = await navidrome.native_json("GET", "user/" + segment(user_id))
    name = user.get("userName") if isinstance(user, dict) else None
    return name if isinstance(name, str) and name else None


def _name(work: Callable[..., Any]) -> str:
    return getattr(work, "__qualname__", None) or type(work).__name__


def create_app(settings: Settings, *, resolver: Resolver = system_resolver) -> ShijhonApp:
    return ShijhonApp(settings, resolver=resolver)

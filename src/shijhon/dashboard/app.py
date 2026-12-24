"""The dashboard: Jinja2 pages and plain forms under ``/shijhon`` on Shijhon's own address.

``/shijhon`` cannot collide with Navidrome, whose paths are ``/app``, ``/api``, ``/rest``,
``/auth``, ``/share``, ``/jellyfin``, ``/backgrounds``, ``/debug`` and its metrics path
(everything else redirects to ``/app``), unless Navidrome's own ``BaseURL`` is set to
``/shijhon``. Server-rendered pages and forms: every change is a form post answered with a
redirect. Small scripts improve the restart waiting page and playlist forms.
"""

from __future__ import annotations

from typing import Any

from starlette.applications import Starlette
from starlette.responses import Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from shijhon.dashboard import webapp
from shijhon.dashboard.artwork import Pages as ArtworkPages
from shijhon.dashboard.catalog_search import Pages as CatalogSearchPages
from shijhon.dashboard.cleanup_pages import CleanupPages
from shijhon.dashboard.collection import Pages as CollectionPages
from shijhon.dashboard.core import PATH, Host
from shijhon.dashboard.credits import Pages as CreditPages
from shijhon.dashboard.diagnostics_pages import DiagnosticsPages
from shijhon.dashboard.discovery import Pages as DiscoveryPages
from shijhon.dashboard.downloads import Pages as DownloadPages
from shijhon.dashboard.exclusions import Pages as ExclusionPages
from shijhon.dashboard.home import Pages as HomePages
from shijhon.dashboard.joined_artists import Pages as JoinedArtistPages
from shijhon.dashboard.library_pages import LibraryPages
from shijhon.dashboard.library_setup import Pages as LibrarySetupPages
from shijhon.dashboard.music_imports import Pages as MusicImportPages
from shijhon.dashboard.new_releases import Pages as NewReleasePages
from shijhon.dashboard.personal_pages import PersonalPages
from shijhon.dashboard.playlists import Pages as PlaylistPages
from shijhon.dashboard.signin_pages import SignInPages
from shijhon.dashboard.songs import Pages as SongPages
from shijhon.delivery.netpolicy import Resolver, system_resolver


class _Static(StaticFiles):
    """The stylesheet and scripts, checked again on every page (a 304 when unchanged), so a
    browser never pairs a new page with a file it kept from before an upgrade."""

    def file_response(self, *args: Any, **kwargs: Any) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers["cache-control"] = "no-cache"
        return response


class Dashboard(LibraryPages, DiagnosticsPages, CleanupPages, PersonalPages, SignInPages):
    def __init__(
        self,
        host: Host,
        *,
        resolver: Resolver = system_resolver,
    ) -> None:
        super().__init__(host, resolver=resolver)
        page = self._page
        routes = [
            Route("/", self.home),
            Route("/sign-in", self.sign_in_page, methods=["GET"]),
            Route("/sign-in", self.sign_in, methods=["POST"]),
            Route("/sign-out", self.sign_out, methods=["POST"]),
            Route("/addons", page(self.addons_page), methods=["GET"]),
            Route("/addons", page(self.addon_add), methods=["POST"]),
            Route("/addons/configuration", page(self.addons_hand_back), methods=["POST"]),
            Route("/addons/plan", page(self.addons_plan), methods=["POST"]),
            Route("/addons/enabled", page(self.addons_enabled), methods=["POST"]),
            Route("/addons/first-steps", page(self.addons_first_steps), methods=["POST"]),
            Route("/addons/test-song", page(self.addons_test_song), methods=["POST"]),
            Route(
                "/addons/test-song/audio/{result}", page(self.addons_test_audio), methods=["GET"]
            ),
            Route("/addons/{addon:int}/enabled", page(self.addon_enabled), methods=["POST"]),
            Route(
                "/addons/{addon:int}/check-again", page(self.addon_check_again), methods=["POST"]
            ),
            Route("/addons/{addon:int}/settings", page(self.addon_settings), methods=["POST"]),
            Route("/addons/{addon:int}/remove", page(self.addon_remove), methods=["POST"]),
            Route("/addons/{addon:int}/catalog", page(self.addon_catalog), methods=["POST"]),
            Route("/playback", page(self.section_page), methods=["GET", "POST"]),
            Route("/catalog", page(self.section_page), methods=["GET", "POST"]),
            Route("/catalog/check", page(self.catalog_check_now), methods=["POST"]),
            Route("/catalog/wait", page(self.catalog_wait_save), methods=["POST"]),
            Route("/sound", page(self.section_page), methods=["GET", "POST"]),
            Route("/listenbrainz", page(self.section_page), methods=["GET", "POST"]),
            Route("/agent-access", page(self.section_page), methods=["GET", "POST"]),
            Route("/notifications", page(self.section_page), methods=["GET", "POST"]),
            Route("/notifications/test", page(self.notification_test), methods=["POST"]),
            Route("/library", page(self.library_page), methods=["GET"]),
            Route("/library/settings", page(self.library_save), methods=["POST"]),
            Route("/library/album/{album}", page(self.library_album), methods=["POST"]),
            Route("/library/bulk", page(self.library_bulk), methods=["POST"]),
            Route("/library/bulk/stop", page(self.library_bulk_stop), methods=["POST"]),
            Route("/cleanup", page(self.cleanup_page), methods=["GET"]),
            Route("/cleanup/settings", page(self.cleanup_save), methods=["POST"]),
            Route("/cleanup/downloads", page(self.cleanup_save), methods=["POST"]),
            Route("/cleanup/check", page(self.cleanup_check), methods=["POST"]),
            Route("/diagnostics", page(self.diagnostics_page), methods=["GET"]),
            Route("/grouping/keep", page(self.grouping_keep), methods=["POST"]),
            Route("/settings/find", page(self.find_page), methods=["GET"]),
            Route("/settings/find.json", page(self.find_index), methods=["GET"]),
            Route("/restart", page(self.restart_now), methods=["POST"]),
            Route("/upgrade-alert", page(self.upgrade_alert_dismiss), methods=["POST"]),
            Route("/restarting", page(self.restarting_page), methods=["GET"]),
            Route("/alive", self.alive, methods=["GET"]),
            Route(
                "/appearance", self._personal_page(self.appearance_page), methods=["GET", "POST"]
            ),
            Route("/quality", self._personal_page(self.quality_page), methods=["GET", "POST"]),
            Mount("/static", _Static(packages=[("shijhon.dashboard", "static")])),
        ]
        routes.extend(webapp.routes(self.path, self.env))
        routes.extend(DownloadPages(self).routes())
        routes.extend(NewReleasePages(self).routes())
        playlists = PlaylistPages(self)
        routes.extend(playlists.routes())
        routes.extend(HomePages(playlists).routes())
        routes.extend(DiscoveryPages(playlists).routes())
        routes.extend(ExclusionPages(playlists).routes())
        routes.extend(SongPages(playlists).routes())
        routes.extend(ArtworkPages(playlists).routes())
        routes.extend(LibrarySetupPages(self).routes())
        routes.extend(MusicImportPages(self).routes())
        routes.extend(CreditPages(self).routes())
        routes.extend(CatalogSearchPages(self).routes())
        routes.extend(CollectionPages(self).routes())
        routes.extend(JoinedArtistPages(self).routes())
        self.app = Starlette(routes=[Mount(PATH, routes=routes)])

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        await self.app(scope, receive, send)

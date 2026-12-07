"""The Diagnostics page."""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import ipaddress
import logging
import time
from typing import Any

import anyio
import httpx
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from shijhon import __version__
from shijhon.backups.control import read_last
from shijhon.catalog import plugin
from shijhon.catalog.addon import AddonCatalog
from shijhon.config import LOOPBACK_HOSTS
from shijhon.dashboard import status
from shijhon.dashboard.addon_pages import AddonPages
from shijhon.dashboard.auth import Session
from shijhon.dashboard.core import HEADERS, PATH, _secure, printable
from shijhon.dashboard.fields import format_number
from shijhon.dashboard.report import bug_report
from shijhon.dashboard.saved import effective
from shijhon.dashboard.settings_pages import SettingsPages
from shijhon.delivery.traces import Later, PlayTrace, Routing
from shijhon.health import Report, Result
from shijhon.proxy.apps import CATALOG_METHODS, FOLDERS, App
from shijhon.proxy.upstream import CLIENT_LEFT, SENT_WHOLE, STOPPED

log = logging.getLogger(__name__)


# What a routing at byte zero was for, in Diagnostics' words.
PURPOSES = {
    "play": "Play",
    "ahead": "App's fetch ahead",
    "alone": "App's fetch ahead",
    "warm": "Next song opened",
    "download": "Download",
}


# What a later request of a play was, in Diagnostics' words.
_LATER = {
    "resume": "Resume",  # (inferred: its range begins where the bytes sent last stopped)
    "seek": "Seek",
    "start again": "Its start asked again",
}
_ENDINGS = {
    SENT_WHOLE: "sent to its end",
    CLIENT_LEFT: "then the client disconnected",
    STOPPED: "then the answer was stopped",
}


def _ending(sent: int | None, ending: str) -> tuple[str, bool]:
    """How an answer of a play ended, in words, and whether that was a delivery failure."""
    if sent is None:
        return "still being sent", False
    return f"{status.size_text(sent)}, {_ENDINGS.get(ending, ending)}", ending not in _ENDINGS


def _asked(later: Later) -> str:
    """The range a later request asked for, in words."""
    if later.ranged == "none":
        return "no range"
    if later.ranged != "bytes":
        return "a range Shijhon could not read"
    if later.first is None:
        return f"its last {later.last:,} bytes"
    if later.last is None:
        return f"from byte {later.first:,}"
    return f"bytes {later.first:,} to {later.last:,}"


def _later_line(later: Later) -> dict[str, Any]:
    """One later request of a play, for Recent starts."""
    what = f"{_LATER.get(later.what, later.what)} ({_asked(later)})"
    if not later.answered:
        return {"at": later.at, "text": f"{what}: no audio, {later.failed}.", "error": True}
    where = {
        "held": "from the copy Shijhon holds",
        "link": f"from {later.source or 'the add-on'}'s link",
        "renewed": f"from a new link of {later.source or 'the add-on'}",
        "navidrome": "forwarded to Navidrome, the library's copy",
    }.get(later.answered, later.answered)
    if later.final:
        where += ", in final form"
    if later.status not in (200, 206):
        where += f", HTTP {later.status}"
    ended, failed = _ending(later.sent, later.ending)
    if later.seconds is None:
        text = f"{what}: {where}, no audio sent; {ended}."
    else:
        seconds = format_number(round(later.seconds, 3))
        text = f"{what}: {where}, first audio after {seconds} s; {ended}."
    return {"at": later.at, "text": text, "error": failed}


def _play_view(play: PlayTrace | None) -> dict[str, Any] | None:
    """What happened later in a play whose start is in Recent starts (None: not followed,
    or nothing known yet)."""
    if play is None or (play.sent is None and not play.later):
        return None
    lines: list[dict[str, Any]] = []
    if play.sent is not None or play.ending:
        form = "in final form" if play.final else "the add-on's file as it is"
        ended, failed = _ending(play.sent, play.ending)
        lines.append({"at": None, "text": f"Its first answer, {form}: {ended}.", "error": failed})
    lines += [_later_line(later) for later in list(play.later)]
    return {"id": play.id, "lines": lines, "more": play.more}


def _start_view(start: Routing) -> dict[str, Any]:
    """A start in Recent starts, with what happened later in its play."""
    return {
        **dataclasses.asdict(dataclasses.replace(start, play=None)),
        "purpose": PURPOSES.get(start.purpose, start.purpose),
        "play": _play_view(start.play),
    }


def _catalog_label(kind: str) -> str:
    """The catalog of ``kind`` in words: its adapter's label ("" for none)."""
    adapter = plugin.find(kind)
    return adapter.label if adapter is not None else ("" if kind == plugin.NONE else kind)


def _catalog_addon(catalog: Any) -> str:
    """The name of the add-on the running catalog is taken from ("": from none)."""
    inner = getattr(catalog, "inner", catalog)
    return inner.name if isinstance(inner, AddonCatalog) else ""


def _origin(url: str) -> str:
    try:
        parsed = httpx.URL(url)
    except (httpx.InvalidURL, ValueError, TypeError):
        return "?"
    port = f":{parsed.port}" if parsed.port else ""
    return f"{parsed.scheme}://{parsed.host}{port}"


def _apps_address(request: Request, prefix: str = "") -> tuple[str, bool]:
    """The address apps connect to: the one this page was reached at (behind a reverse
    proxy, the proxy's), with Shijhon's path prefix (``[server] path_prefix``), and whether
    it is the computer's own, which other devices can't use."""
    host = request.url.hostname or ""
    try:
        local = host in LOOPBACK_HOSTS or ipaddress.ip_address(host).is_loopback
    except ValueError:
        local = False
    scheme = "https" if _secure(request) else request.url.scheme
    return f"{scheme}://{request.url.netloc}{prefix}", local


# A connected app's API style, whether it can show the catalog's results, and how it
# searches, in Diagnostics' words.
APP_STYLES = {
    "id3": "Artists and albums (ID3)",
    "folders": "Folders",
    "both": "Artists and albums, and folders",
    "native": "Navidrome's own",
    "playback": "No browsing seen",
}
APP_CATALOG = {
    "can": "Its views can show them",
    "cannot": "The views it used don't show them",
    "unknown": "Not known yet",
}
APP_SEARCH = {
    "server": "Searches the server",
    "copies": "Copies the library, and probably searches the copy (a guess)",
    "device": "Probably searches a copy on the device (a guess)",
    "unknown": "Not known yet",
}
# The add-on health states that need someone (``_health``).
ATTENTION = ("needs_sign_in", "manifest_unreachable", "failing")


def _app_row(app: App) -> dict[str, Any]:
    return {
        "name": app.name,
        "last": app.last,
        "requests": app.requests,
        "style": APP_STYLES.get(app.style, app.style),
        "catalog": APP_CATALOG.get(app.catalog, app.catalog),
        "search": APP_SEARCH.get(app.search, app.search),
    }


def _readiness_view(report: Report | None) -> dict[str, dict[str, str]]:
    """Each result by key, in the page's words."""
    if report is None:
        return {}
    return {
        result.key: {
            "state": result.state,
            "words": result.known.words,
            "level": result.known.level,
            "reason": result.known.reason,
            "step": result.known.step,
            "detail": result.detail,
            "value": result.value,
        }
        for result in report.results
    }


class DiagnosticsPages(AddonPages, SettingsPages):
    async def capabilities(self) -> tuple[Result, ...]:
        """The optional capabilities for the readiness check (``readiness.py``), from what
        Shijhon knows already - nothing is asked of the catalog or the add-ons here: the
        catalog (chosen, connected, answering at its last check, not resting after errors)
        and the add-ons' audio (as their health on Add-ons says)."""
        services = self.services
        if services is None:
            return ()
        catalog = services.catalog
        running = self.running or self.host.configured
        saved = (
            effective(self.host.configured, await self.saved.all(), locked=self.host.locked)[0]
            if self.saved is not None
            else running
        )
        if saved.catalog.kind != running.catalog.kind:
            catalog_state = "awaiting restart"  # (another one saved: used after a restart)
        elif catalog is None:
            catalog_state = "off" if running.catalog.kind == plugin.NONE else "not connected"
        else:
            additions = services.additions
            resting = additions is not None and additions.clock() < additions.resting_until
            check = self.catalog_check
            if resting or (check is not None and not check.ok):
                catalog_state = "failing"
            else:
                catalog_state = "on" if check is not None else "unchecked"
        addons = [
            addon
            for addon in await services.sources.stored()
            if addon.enabled and not self._catalog_only(addon)
        ]
        states = [self._health(addon)["state"] for addon in addons]
        if not states:
            audio = "none"
        elif any(state in ATTENTION for state in states):
            audio = "attention"
        elif "ok" in states:
            audio = "ok"
        elif "cooling_down" in states:
            audio = "cooling down"  # (none working, some resting: not "working")
        else:
            audio = "not checked"
        return Result("catalog", catalog_state), Result("audio", audio)

    async def grouping_keep(self, request: Request, session: Session) -> Response:
        """Keep the library's new album grouping (Navidrome regrouped the library):
        Shijhon notes it, and music is added again."""
        grouping = self.services.grouping if self.services is not None else None
        if grouping is not None:
            shown = str(request.state.form.get("rule", ""))
            # (Navidrome does not answer, or the grouping is another than the one shown by
            # now: nothing noted, and Diagnostics shows it as it is.)
            with contextlib.suppress(ValueError):
                await grouping.accept(printable(session.username), shown)
            if self.host.readiness is not None:
                await self.host.readiness.check(fresh=True)
        return RedirectResponse(f"{self.path}/diagnostics", status_code=303, headers=HEADERS)

    async def diagnostics_page(self, request: Request, session: Session) -> Response:
        assert self.store is not None and self.saved is not None
        services = self.services
        addons = await self._stored()
        results: dict[str, Any] = {}

        async def navidrome() -> None:
            results["navidrome"] = await status.navidrome_status(
                services.navidrome if services else None
            )

        async def manifests() -> None:
            await self.checks.check(addons)

        async def catalog() -> None:
            results["catalog"] = (
                await self._catalog_status(await self.saved.all()) if self.saved else {}
            )

        async def storage() -> None:
            if self._storage is None or time.time() - self._storage.at > 300:
                assert self.store is not None
                self._storage = await status.storage(
                    self.store, self.host.configured.navidrome.library_path
                )

        async def ready() -> None:
            readiness = self.host.readiness
            # (After the catalog's and the add-ons' checks: the optional results use them.)
            results["readiness"] = (
                await readiness.check(fresh=True) if readiness is not None else None
            )

        async with anyio.create_task_group() as group:
            for work in (navidrome, manifests, catalog, storage):
                group.start_soon(work)
        await ready()
        chain: list[dict[str, Any]] = [
            {
                "addon": addon,
                "order": index + 1,
                "health": self._health(addon),
                "version": (
                    c.manifest.version if (c := self.checks.known(addon)) and c.manifest else ""
                ),
                "starts": self._plan_addon(addon),
            }
            for index, addon in enumerate(addons)
        ]
        deliverer = services.deliverer if services is not None else None
        starts = list(reversed(deliverer.recent)) if deliverer is not None else []
        running = self.running or self.host.configured
        apps_address, apps_address_local = _apps_address(request, self.path.removesuffix(PATH))
        schema = await status.schema(self.store)
        bundled = status.bundled_schema()
        errors = self.errors.recent()
        # (In a worker thread: a message's kind may read its source file the first time.)
        report = await anyio.to_thread.run_sync(
            functools.partial(
                bug_report,
                version=__version__,
                navidrome_version=results["navidrome"].version,
                tested_with=status.PINNED_NAVIDROME,
                schema=schema,
                bundled=bundled,
                started=self.started_at,
                readiness=results["readiness"],
                addons=[item["health"]["state"] for item in chain],
                errors=errors,
            )
        )
        return await self._render(
            "diagnostics.html",
            session=session,
            current="diagnostics",
            checked_at=time.time(),
            apps_address=apps_address,
            apps_address_local=apps_address_local,
            nd=results["navidrome"],
            nd_url=(
                f"{self.host.configured.navidrome.socket} (socket)"
                if self.host.configured.navidrome.socket is not None
                else _origin(self.host.configured.navidrome.url)
            ),
            pinned=status.PINNED_NAVIDROME,
            chain=chain,
            catalog=results["catalog"],
            catalog_label=_catalog_label(running.catalog.kind),
            # The add-on a catalog is taken from.
            catalog_addon=_catalog_addon(self.services and self.services.catalog),
            catalog_region=getattr(self.services and self.services.catalog, "region", ""),
            schema=schema,
            bundled=bundled,
            started=self.started_at,
            storage=self._storage,
            # The music folder's files are to get their artist lists, but Shijhon cannot write.
            library_read_only=bool(
                services is not None
                and services.artist_lists is not None
                and await anyio.to_thread.run_sync(services.artist_lists.read_only)
            ),
            database_private=status.private_mode(self.host.configured.database_path),
            errors=errors,
            readiness=_readiness_view(results["readiness"]),
            report=report,
            apps=[_app_row(app) for app in self.host.apps.seen()],
            # Whether apps that browse by folder can show the catalog's results (one place:
            # ``CATALOG_METHODS``).
            folders_show_catalog=bool(FOLDERS & CATALOG_METHODS),
            starts=[_start_view(start) for start in starts],
            backups=await anyio.to_thread.run_sync(self._backups_view),
        )

    def _backups_view(self) -> dict[str, Any]:
        """The last backup the backup job reported (``backups/control.py``)."""
        last = read_last(self.host.configured.state_dir)
        return {"last": dataclasses.asdict(last) if last is not None else None}

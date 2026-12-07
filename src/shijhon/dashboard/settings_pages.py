"""The settings pages of the Server section (Playback, Catalog, Sound analysis,
ListenBrainz, Agent access, Notifications), the settings search and restarts.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import time
from typing import Any
from urllib.parse import urlsplit

import anyio
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse, Response

from shijhon.catalog import plugin
from shijhon.config import LOOPBACK_HOSTS
from shijhon.dashboard import finder, sections, status
from shijhon.dashboard.addon_pages import _identity_kept
from shijhon.dashboard.auth import Session
from shijhon.dashboard.core import (
    DOWNLOAD_LIMITS,
    HEADERS,
    PLAN_SETTINGS,
    DashboardCore,
    Flash,
    _saved,
    own_page,
    printable,
)
from shijhon.dashboard.fields import Group
from shijhon.dashboard.saved import catalog_problem, effective, out_of_place, withheld
from shijhon.dashboard.times import day
from shijhon.store import skipped

log = logging.getLogger(__name__)


PAGE_SECTIONS = {
    "playback": "delivery",
    "catalog": "catalog",
    "sound": "audiomuse",
    "listenbrainz": "listenbrainz",
    "agent-access": "agents",
    "notifications": "notifications",
}


SECTION_WORDS = {
    "playback": (
        "Playback",
        "How Shijhon finds audio for songs you don't own, and how long apps wait for it.",
    ),
    "catalog": (
        "Catalog",
        "The music Shijhon shows beyond your own, in searches, artist pages and complete albums.",
    ),
    "sound": (
        "Sound analysis",
        "AudioMuse-AI analyzes how your songs sound; described playlists use it as a hint.",
    ),
    "listenbrainz": (
        "ListenBrainz",
        "Songs and artists that ListenBrainz's listeners play together, for radio and similar"
        " artists, discovery mixes and agents. Accounts can also choose it on the Playlists"
        " page for their listening history and for MusicBrainz tags. Only artist and song"
        " names are sent, and the ListenBrainz username an account entered for its history.",
    ),
    "notifications": (
        "Notifications",
        "Shijhon tells you when something needs a person, through Apprise: on your phone, in a"
        " chat or by email, without opening the dashboard.",
    ),
    "agent-access": (
        "Agent access",
        "People connect the AI agents they already use over MCP, sign in with their"
        " Navidrome account, and ask for playlists in their own words.",
    ),
}


# The page that waits for a restart: its script file and what that asks, nothing more.
RESTARTING_POLICY = HEADERS["content-security-policy"] + "; script-src 'self'; connect-src 'self'"


# Of [search], on the Catalog page (a form of its own): the wait for the catalog, and how
# saved radios are refreshed and picked from.
SEARCH_WAIT = ("budget_seconds", "radio_max_age_days", "radio_varied_picks")
SEARCH_GROUP = "Searches, artist pages and radio"


SEARCH_WAIT_FORM = "wait"


# The Catalog page's one choice of the catalog: "none", an installed adapter's kind, or an
# add-on's catalog as this prefix with the add-on's name (kind "addon" with its "addon").
ADDON_CHOICE = "addon:"


# Where each page shows settings, in the sidebar's order: what the search finds.
SETTINGS_PAGES = (
    finder.Shown("addons", "Add-ons", "delivery", only=PLAN_SETTINGS, level=0, anchor="plan"),
    finder.Shown("playback", "Playback", "delivery", without=(*DOWNLOAD_LIMITS, *PLAN_SETTINGS)),
    finder.Shown("catalog", "Catalog", "catalog"),
    finder.Shown("catalog", "Catalog", "search", only=SEARCH_WAIT, level=1, group=SEARCH_GROUP),
    finder.Shown("library", "Library", "fill"),
    finder.Shown("agent-access", "Agent access", "agents"),
    finder.Shown("sound", "Sound analysis", "audiomuse"),
    finder.Shown("listenbrainz", "ListenBrainz", "listenbrainz"),
    finder.Shown("cleanup", "Cleanup", "cleanup", level=0),
    finder.Shown(
        "cleanup", "Cleanup", "delivery", only=DOWNLOAD_LIMITS, level=0, group="Saved audio"
    ),
    finder.Shown("notifications", "Notifications", "notifications"),
)


FIND_RESULTS = 8  # results the sidebar's field lists; the page of results has them all


def _own_page(path: str, target: str) -> str:
    """A dashboard page's path as given (where to go after a restart); Diagnostics for
    anything else."""
    if len(target) > 200:
        return f"{path}/diagnostics"
    return own_page(path, target) or f"{path}/diagnostics"


class SettingsPages(DashboardCore):
    # --- settings sections (Playback, Catalog) ------------------------------------------

    async def section_page(self, request: Request, session: Session) -> Response:
        page = request.url.path.removeprefix(self.path + "/")
        section = PAGE_SECTIONS[page]
        assert self.saved is not None
        if request.method == "POST":
            return await self._section_save(request, session, page, section)
        flash = self._flash_for(session, page)
        return await self._section_render(
            session, page, section, flash=flash, show=request.query_params.get("show", "")
        )

    async def _section_render(
        self,
        session: Session,
        page: str,
        section: str,
        *,
        flash: Flash | None = None,
        form: dict[str, str] | None = None,
        problems: dict[str, sections.Problem] | None = None,
        status_code: int = 200,
        wait: tuple[dict[str, str], dict[str, sections.Problem]] | None = None,
        first_step: bool = False,
        show: str = "",
    ) -> Response:
        """``wait``: the Catalog page's second form (the wait for the catalog) as it
        was sent, with its problems. ``first_step``: the form chose another catalog,
        whose settings this page now has to be entered - the page a refused save shows,
        with a notice in place of the refusal and its marks. ``show``: the id of a
        setting a search result links to (the folds it is in are open)."""
        assert self.saved is not None
        saved = await self.saved.all()
        notes: dict[str, str] = {}
        if page == "playback":  # (which add-ons are a catalog only: their manifests say)
            await self.checks.check(await self._stored())
            notes = {name: "catalog only" for name in await self._catalog_only_names()}
        names = await self._addon_names(section)
        extra: dict[str, Any] = {}
        shown = dict(problems or {})
        # (The second form's flash is its own: not the main form's status.)
        waited = flash if flash is not None and flash.part == SEARCH_WAIT_FORM else None
        flash = None if waited is not None else flash
        shown_catalog, shown_addon = plugin.NONE, ""
        if page == "catalog":
            extra = await self._catalog_status(saved)
            applying_catalog = effective(self.host.configured, saved, locked=self.host.locked)[
                0
            ].catalog
            shown_catalog = sections.form_kind(
                section, applying_catalog, form, self.host.locked.get(section, {})
            )
            shown_addon = str(getattr(applying_catalog, "addon", ""))
            if shown_catalog == "addon":
                identity_info, form = await self._catalog_identity_form(applying_catalog, form)
                extra.update(identity_info)
                shown_addon = identity_info["identity_addon"]
            missing = extra["problem"]
            if missing is not None and form is None:  # the row too, as the page notice says
                shown[missing["key"]] = sections.Problem(missing["row"], "")
            # How long searches and artist pages wait for the catalog ([search]).
            rows = sections.rows(
                "search",
                self.host.configured,
                saved,
                addon_names=[],
                form=wait[0] if wait else None,
                problems=wait[1] if wait else None,
                just_saved=list(waited.keys) if waited else None,
                date=day,
                locked=self.host.locked,
            )
            extra["wait"] = [r for _, group in rows for r in group if r["name"] in SEARCH_WAIT]
            extra["wait_group"] = Group("wait", SEARCH_GROUP, more=True)
            extra["wait_status"] = (
                waited.status if waited else "Not saved" if wait and wait[1] else ""
            )
            extra["wait_saved"] = bool(waited and waited.status)
            # (A saved value that no longer fits is not in use: said, like the page's own.)
            extra["wait_problem"] = self.problems.get("search")
        if page == "sound":
            extra = await self._sound_status(saved)
        if page == "agent-access":
            extra = self._agent_status(saved)
        if page == "notifications":
            extra = self._notification_status()
        groups = sections.rows(
            section,
            self.host.configured,
            saved,
            addon_names=names,
            addon_notes=notes,
            form=form,
            problems=shown,
            just_saved=list(flash.keys) if flash else None,
            date=day,
            locked=self.host.locked,
            unmarked=first_step,
        )
        if page == "catalog" and "identity_addon" in extra:
            for _, identity_rows in groups:
                for identity_row in identity_rows:
                    if identity_row["name"] != "identity":
                        continue
                    identity_row["help"] = extra["identity_notice"]
                    if identity_row["kind"] != "locked":
                        identity_row.update(
                            kind="confirmed_identity",
                            claim=extra["identity_confirm"],
                            checked=bool(
                                form
                                and form.get("identity-addon") == extra["identity_addon"]
                                and form.get("confirm-identity") == extra["identity_confirm"]
                            ),
                        )
        choice = None
        if page == "catalog":
            choice = await self._one_catalog_choice(groups, shown_catalog, shown_addon)
            found = extra["problem"]
            if choice is not None and found is not None and found["key"] == "addon":
                found.update(id=choice["id"], label=choice["label"])  # (its row is the choice)
        if page == "playback":  # downloaded audio's limits are on Cleanup, the plan's on Add-ons
            elsewhere = (*DOWNLOAD_LIMITS, *PLAN_SETTINGS)
            groups = [
                (group, [row for row in members if row["name"] not in elsewhere])
                for group, members in groups
            ]
        # The rows the notices above the form link to are shown, under "More settings" too;
        # so is the Catalog page's wait (its own form, in the fold) after a failed save.
        linked = {extra["problem"]["id"]} if extra.get("problem") else set()
        linked |= {item["id"] for key in ("withheld", "displaced") for item in extra.get(key, ())}
        linked |= {show} if show else set()
        groups, fold = sections.folded(
            groups, problems=shown, linked=frozenset(linked), also=extra.get("wait")
        )
        if extra.get("wait_problem"):
            fold = dataclasses.replace(fold, open=True)
        applying = getattr(
            effective(self.host.configured, saved, locked=self.host.locked)[0], section
        )
        kind = sections.form_kind(section, applying, form, self.host.locked.get(section, {}))
        labels = {f.key: (f.id, f.meta.label) for f in sections.fields_of(section, kind)}
        if choice is not None:  # the add-on is chosen with the catalog: one row says both
            labels["addon"] = (choice["id"], choice["label"])
        context: dict[str, Any] = {
            "title": SECTION_WORDS[page][0],
            "summary": SECTION_WORDS[page][1],
            "page": page,
            "groups": groups,
            "fold": fold,
            "notices": [
                (labels[k][0], labels[k][1], p.notice)
                for k, p in (problems or {}).items()
                if not first_step
            ],
            "form_status": flash.status
            if flash
            else ("Not saved" if problems and not first_step else ""),
            "saved_ok": bool(flash and flash.status),
            "words": flash.words if flash else "",
            "tone": flash.tone if flash else "info",
            "problem": self.problems.get(section),
            "extra": extra,
            # The catalog whose adapter settings the form holds (sections.SHOWN_KIND).
            "shown_kind": (sections.SHOWN_KIND, kind) if section == "catalog" else None,
            "first_step": first_step,
        }
        return await self._render(
            "section.html", session=session, current=page, status_code=status_code, **context
        )

    async def _one_catalog_choice(
        self, groups: sections.Rows, kind: str, addon: str
    ) -> dict[str, Any] | None:
        """The Catalog page's choice of the catalog as one select (``ADDON_CHOICE``): none,
        each add-on that supplies a catalog, and the installed adapters as legacy - in place
        of the kind's select and the add-on's. Returns its row; None where the environment
        sets the kind or the add-on (the two rows stay as they are)."""
        env = self.host.locked.get("catalog", {})
        rows = [row for _, members in groups for row in members]
        choice = next((row for row in rows if row["name"] == "kind"), None)
        if "kind" in env or "addon" in env or choice is None or choice["kind"] != "select":
            return None
        addons = await self._stored()  # (their manifests read by _addon_names just now)
        listed = [a for a in addons if self._has_catalog(a)]
        options = [(plugin.NONE, "None")]
        options += [
            (ADDON_CHOICE + a.name, a.name if a.enabled else f"{a.name} (off)") for a in listed
        ]
        if kind == "addon" and addon not in {a.name for a in listed}:
            stored = next((a for a in addons if a.name == addon), None)
            check = self.checks.known(stored) if stored is not None else None
            note = (
                sections.NOT_LISTED
                if stored is None
                else "no catalog"
                if check is not None and check.manifest is not None
                else "not answering"
            )
            options.append(
                (ADDON_CHOICE + addon, f"{addon} ({note})" if addon else "An add-on, not named yet")
            )
        options += [
            (name, f"{adapter.label} (legacy)")
            for name, adapter in plugin.installed().items()
            if name != "addon"
        ]
        choice["options"] = options
        choice["chosen"] = ADDON_CHOICE + addon if kind == "addon" else kind
        if not listed:
            choice["help"] = (
                f"{choice['help']} None of your add-ons supplies a catalog yet: add one on the"
                " Add-ons page."
            )
        for _, members in groups:  # the add-on's own row goes; what it said, the choice says
            for row in [row for row in members if row["name"] == "addon"]:
                members.remove(row)
                choice["problem"] = choice["problem"] or row["problem"]
        return choice

    async def _section_save(
        self, request: Request, session: Session, page: str, section: str
    ) -> Response:
        form: dict[str, str] = request.state.form
        if page == "catalog":
            assert self.saved is not None
            saved = await self.saved.all()
            applying = effective(self.host.configured, saved, locked=self.host.locked)[0].catalog
            env = self.host.locked.get("catalog", {})
            picked = form.get("kind", "")
            if picked.startswith(ADDON_CHOICE) and "kind" not in env and "addon" not in env:
                # The one choice names the add-on: its catalog's settings are on the form.
                form.update(
                    {
                        "kind": "addon",
                        "addon": picked.removeprefix(ADDON_CHOICE),
                        sections.SHOWN_KIND: "addon",
                    }
                )
            if sections.form_kind(section, applying, form, env) == "addon":
                chosen = (
                    str(getattr(applying, "addon", ""))
                    if "addon" in env
                    else form.get("addon", str(getattr(applying, "addon", "")))
                )
                declared = await self._addon_identity(chosen)
                # (Its identity is confirmed apart, on the page that shows its claim: a
                # checkbox for another add-on's claim confirms nothing.)
                if "identity" not in env:
                    # A posted text value cannot confirm a claim. Only the control
                    # bound to the declaration reviewed for this add-on can do that.
                    form["identity"] = _identity_kept(applying, chosen, declared)
                    if (
                        declared is not None
                        and form.get("identity-addon") == chosen
                        and form.get("confirm-identity") == declared
                    ):
                        form["identity"] = declared
        submitted, written, _ = await self._save(session, section, form)
        if written is None and submitted.first_step:
            # Another catalog was chosen, and its settings are needed: the page for it,
            # as a refused save shows it, without the refusal - nothing was wrong with the
            # form, and nothing is saved before those settings are entered.
            return await self._section_render(
                session, page, section, form=form, problems=submitted.problems, first_step=True
            )
        if written is None:
            return await self._section_render(
                session, page, section, form=form, problems=submitted.problems, status_code=400
            )
        words = ""
        if written.displaced:  # (the catalog's: a saved value its new address does not get)
            kind = sections.kind_of(section, submitted.candidate)
            labels = {f.key: f.meta.label for f in sections.fields_of(section, kind)}
            names = ", ".join(f"“{labels.get(key, key)}”" for key, _ in written.displaced)
            places = sorted({labels.get(address, address) for _, address in written.displaced})
            words = (
                f"Removed, as saved for another address: {names}. What is saved for one"
                f" {' or '.join(places).lower()} is not sent to another: enter it again if"
                " the address in use now needs it."
            )
        self._remember(
            session,
            Flash(
                page, words=words, keys=tuple(written.changed), status=_saved(written), tone="info"
            ),
        )
        return self._see(f"/{page}")

    # --- restart ------------------------------------------------------------------------

    async def restart_now(self, request: Request, session: Session) -> Response:
        """ "Restart Shijhon": the orderly stop a stop signal gives; the process exits, and
        whatever runs it starts it again (``ShijhonApp.begin_restart``). Pressed again
        while one is under way: the waiting page, nothing more. Refused, with the reason
        on a page, where nothing would start Shijhon again, where the configuration as it
        is now would not bring it back here (it is read first, as the next start reads
        it), and while it stops."""
        return await self._restart(
            session, _own_page(self.path, request.state.form.get("next", ""))
        )

    async def upgrade_alert_dismiss(self, request: Request, session: Session) -> Response:
        """Dismiss the alert about an upgrade without its snapshot: its record goes, and the
        state its notification was sent for ends."""
        target = _own_page(self.path, request.state.form.get("next", ""))
        if self.skipped is not None and self.store is not None:
            await skipped.dismiss(self.store)
            self.skipped = None
            notices = self.services.notices if self.services is not None else None
            if notices is not None:
                notices.upgraded_without_snapshot(None)
            log.info(
                "dashboard: %s dismissed the alert about the upgrade without a snapshot",
                printable(session.username),
            )
        return RedirectResponse(target, status_code=303, headers=HEADERS)

    async def restarting_page(self, request: Request, session: Session) -> Response:
        """The page shown while Shijhon restarts. Asked of the run that is restarting: the
        page, which waits for the next run (a small script asks ``alive``); asked of any
        other run - the next one, or one that is not restarting - : on to where the restart
        was asked from."""
        target = _own_page(self.path, request.query_params.get("next", ""))
        if request.query_params.get("boot") != self.boot or not self.host.restarting:
            return RedirectResponse(target, status_code=303, headers=HEADERS)
        response = await self._render(
            "restarting.html",
            session=session,
            title="Restarting",
            boot=self.boot,
            next=target,
            refused="",
        )
        # The one page with a script (its own file): it asks this address until the next
        # run answers.
        response.headers["content-security-policy"] = RESTARTING_POLICY
        return response

    async def alive(self, request: Request) -> Response:
        """Which run of Shijhon answers (``boot``, nothing else): open, like the sign-in
        page - the waiting page asks it while nobody may be signed in yet."""
        return PlainTextResponse(self.boot, headers={"cache-control": "no-store"})

    # --- catalog ----------------------------------------------------------------------

    async def _catalog_identity_form(
        self, applying: Any, form: dict[str, str] | None
    ) -> tuple[dict[str, Any], dict[str, str] | None]:
        env = self.host.locked.get("catalog", {})
        values = form or {}
        chosen = (
            str(getattr(applying, "addon", ""))
            if "addon" in env
            else values.get("addon", str(getattr(applying, "addon", "")))
        )
        confirmed = str(getattr(applying, "identity", ""))
        declared = await self._addon_identity(chosen)
        notice = ""
        if declared:
            notice = f"This add-on says its catalog is {declared}."
            if confirmed and confirmed != declared:
                notice += " Its declared identity changed."
            if confirmed != declared:
                notice += (
                    f" Change {env['identity']} to confirm it."
                    if "identity" in env
                    else " Select Confirm this identity and save to use its catalog IDs."
                )
                notice += (
                    " Confirming a different catalog key starts matches and saved catalog"
                    " lists over; music in your library stays."
                )
        elif declared is None:
            notice = (
                "The add-on's catalog identity could not be confirmed. Catalog requests"
                " stop if its declaration changed. Check the add-on before changing"
                " the confirmed identity."
            )
        else:
            notice = (
                "No catalog identity is confirmed. Shijhon keeps this catalog's items"
                " under the add-on's name. Confirming a declared identity later starts"
                " matches and saved catalog lists over; music in your library stays."
            )
            if confirmed:
                notice = (
                    "The chosen add-on declares no catalog identity."
                    + (
                        f" Change {env['identity']} to use items under its name."
                        if "identity" in env
                        else " Select Use the add-on's name and save to use items under its name."
                    )
                    + " Changing the catalog key starts matches and saved catalog"
                    " lists over; music in your library stays."
                )
        if form is not None:
            form = {
                **values,
                "kind": "addon",
                sections.SHOWN_KIND: "addon",
                "addon": chosen,
                "identity": confirmed,
            }
        return {
            "identity_addon": chosen,
            "identity_notice": notice,
            "identity_confirm": declared
            if declared != confirmed and "identity" not in env
            else None,
        }, form

    async def _catalog_status(self, saved: Any) -> dict[str, Any]:
        services = self.services
        catalog = services.catalog if services else None
        applying = effective(self.host.configured, saved, locked=self.host.locked)[0].catalog
        adapter = plugin.find(applying.kind)
        labels = {f.key: (f.id, f.meta.label) for f in sections.fields_of("catalog", applying.kind)}
        info: dict[str, Any] = {
            "kind": applying.kind,
            "running": catalog is not None,
            "label": adapter.label if adapter is not None else "",
            "notice": adapter.notice if adapter is not None else "",
        }
        if catalog is not None and (
            self.catalog_check is None or time.time() - self.catalog_check.at > 60
        ):
            self.catalog_check = await status.check_catalog(catalog)
        info["check"] = self.catalog_check if catalog is not None else None
        resting = None
        additions = services.additions if services else None
        if additions is not None and additions.clock() < additions.resting_until:
            resting = time.time() + (additions.resting_until - additions.clock())
        info["resting"] = resting
        # What keeps the catalog from being built (its adapter says; it may read a file).
        found = await anyio.to_thread.run_sync(catalog_problem, applying)
        key = found[0] if found is not None and found[0] in labels else "kind"
        info["problem"] = (
            None
            if found is None
            else {
                "key": key,
                "id": labels[key][0],
                "label": labels[key][1],
                "row": found[1],
                "notice": found[2],
            }
        )
        # The configuration's settings not sent to an address saved here on another host.
        info["withheld"] = [
            {"label": labels[key][1], "id": labels[address][0], "address": labels[address][1]}
            for key, address in withheld(self.host.configured.catalog, applying)
        ]
        # Values saved here for another address than the one in use: not sent there either.
        info["displaced"] = [
            {"label": labels[key][1], "id": labels[key][0], "address": labels[address][1]}
            for key, address in out_of_place(self.host.configured, saved, self.host.locked)
            if key in labels and address in labels
        ]
        # Albums with a joined artist name to confirm: a fold at the page's end links them.
        lists = services.artist_lists if services else None
        info["joined"] = lists is not None and bool(await lists.proposals(quick=True))
        return info

    async def _sound_status(self, saved: Any) -> dict[str, Any]:
        """The Sound page's status: whether AudioMuse-AI is connected in this run, whether it
        answers, how many songs have facts, when they were read, and what went wrong."""
        applying = effective(self.host.configured, saved, locked=self.host.locked)[0].audiomuse
        services = self.services
        sound = services.playlists.sound if services and services.playlists else None
        info: dict[str, Any] = {
            "configured": bool(applying.url),
            "running": sound is not None,
            "status": None,
        }
        if sound is not None:
            try:
                info["status"] = await sound.status()
            except Exception:
                log.exception("dashboard: the sound analysis status could not be read")
        return info

    def agent_access(self) -> tuple[str, bool]:
        """The MCP address agents reach in this run ("" when agent access is not serving),
        and whether an agent address is set but serving failed (the log says why)."""
        agents = self.host.agents
        if agents is None:
            return "", False
        return (agents.oauth.resource, False) if agents.serving else ("", True)

    def _agent_status(self, saved: Any) -> dict[str, str]:
        """The Agent access page's status: the MCP address agents use in this run ("" when
        agent access is off or failed to start), and the one the saved settings give after
        a restart."""
        applying = effective(self.host.configured, saved, locked=self.host.locked)[0].agents
        running, failed = self.agent_access()
        host = urlsplit(running).hostname
        return {
            "running": running,
            "failed": "true" if failed else "",
            "configured": applying.public_url + self.path + "/mcp" if applying.public_url else "",
            "plain": "true" if running.startswith("http://") and host not in LOOPBACK_HOSTS else "",
        }

    def _notification_status(self) -> dict[str, Any]:
        """The Notifications page's status: how many addresses are in use, and the outcome
        of the last notification when it could not be sent (never an address)."""
        services = self.services
        notices = services.notices if services is not None else None
        if notices is None:
            return {"running": False, "addresses": 0, "failed": None, "sent": None}
        failed = notices.last_failed
        sent = notices.last_sent
        return {
            "running": True,
            "addresses": len(notices.settings.addresses()),
            # (Said only while no notification went out after it.)
            "failed": failed if failed is not None and (sent is None or sent < failed[0]) else None,
            "sent": sent,
        }

    async def notification_test(self, request: Request, session: Session) -> Response:
        """ "Send a test notification": sent now to the addresses in use, and whether each
        took it - in words that never name an address."""
        services = self.services
        notices = services.notices if services is not None else None

        def note(words: str, tone: str) -> Response:
            self._remember(session, Flash("notifications", words=words, tone=tone))
            return self._see("/notifications")

        if notices is None:
            return note("Shijhon is starting: try again in a moment.", "error")
        if not notices.settings.addresses():
            return note("No address is set: enter one and save, then send a test.", "error")
        outcome = await notices.test()
        log.info(
            "dashboard: %s sent a test notification: %s",
            printable(session.username),
            outcome.words(),
        )
        if outcome.ok:
            return note(
                "The test notification was sent. If it did not arrive, check the address with"
                " its service.",
                "ok",
            )
        return note(
            f"The test notification could not be sent: {outcome.words()}. Check the address"
            " and its token with the service; the log says no more than this.",
            "error",
        )

    async def catalog_wait_save(self, request: Request, session: Session) -> Response:
        """The Catalog page's second form: how long a search or an artist page waits for
        the catalog (``[search] budget_seconds``, applied at once)."""
        form = {
            key: value
            for key, value in request.state.form.items()
            if key.removesuffix(sections.CLEAR) in SEARCH_WAIT or key == "csrf"
        }
        # (The wait is the one setting of [search] the dashboard saves: saving it replaces
        # a saved value that did not fit.)
        submitted, written, _ = await self._save(session, "search", form)
        if written is None:
            return await self._section_render(
                session,
                "catalog",
                "catalog",
                wait=(form, submitted.problems),
                status_code=400,
            )
        flash = Flash(
            "catalog",
            keys=tuple(written.changed),
            status=_saved(written),
            part=SEARCH_WAIT_FORM,
        )
        self._remember(session, flash)
        return self._see("/catalog")

    async def catalog_check_now(self, request: Request, session: Session) -> Response:
        services = self.services
        if services is not None and services.catalog is not None:
            self.catalog_check = await status.check_catalog(services.catalog)
        return self._see("/catalog")

    # --- finding a setting ---------------------------------------------------------------

    async def _places(self) -> tuple[finder.Place, ...]:
        """Every setting the pages show; the Catalog page's with the catalog in use."""
        assert self.saved is not None
        applying = effective(self.host.configured, await self.saved.all(), locked=self.host.locked)
        return finder.places(SETTINGS_PAGES, str(applying[0].catalog.kind))

    async def find_page(self, request: Request, session: Session) -> Response:
        """The search for a setting as a page: what the sidebar's field finds without
        JavaScript, and its "all results"."""
        query = request.query_params.get("q", "")[:200]
        found = finder.search(await self._places(), query)
        return await self._render(
            "settings_find.html",
            session=session,
            title="Find a setting",
            query=query,
            found=[(place, place.url(self.path)) for place in found],
        )

    async def find_index(self, request: Request, session: Session) -> Response:
        """The settings the sidebar's field searches in the browser, asked for once when it
        is first used; unchanged since the browser's copy: 304."""
        body = json.dumps(finder.index(await self._places(), self.path), separators=(",", ":"))
        tag = '"' + hashlib.sha256(body.encode()).hexdigest()[:32] + '"'
        headers = {**HEADERS, "cache-control": "private, no-cache", "etag": tag}
        if request.headers.get("if-none-match") == tag:
            return Response(status_code=304, headers=headers)
        return Response(body, media_type="application/json", headers=headers)

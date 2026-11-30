"""The Add-ons page: adding, checking, ordering and configuring add-ons, and the plan."""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import hashlib
import hmac
import json
import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import aiosqlite
import httpx
from markupsafe import Markup
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response

from shijhon import demo
from shijhon.catalog import plugin
from shijhon.catalog.addon import AddonCatalog
from shijhon.config import Settings
from shijhon.dashboard import sections, test_song
from shijhon.dashboard.addons import (
    KEPT,
    REACHES,
    Busy,
    Declared,
    fetch_manifest,
    hidden_mark,
    host_of,
    mark,
    plain_keys,
    representable,
    setting_text,
    shown,
    transfer_limit,
)
from shijhon.dashboard.auth import Session
from shijhon.dashboard.core import (
    HEADERS,
    PLAN_SETTINGS,
    DashboardCore,
    Flash,
    Refused,
    printable,
)
from shijhon.dashboard.fields import Group, Invalid, counted, format_number, parse_number
from shijhon.dashboard.saved import ADDONS, FIRST_STEPS, REMOVE, SHOWN, effective
from shijhon.dashboard.times import hm, when
from shijhon.delivery.addon import NEEDS_SIGN_IN
from shijhon.delivery.bulk import effective_capacity
from shijhon.delivery.netpolicy import Reach
from shijhon.delivery.pacing import Limits, origin
from shijhon.delivery.sources import MAX_LIMIT, USUAL_STARTS, NameTaken, StoredSource, usual_seconds

if TYPE_CHECKING:
    import aiosqlite


log = logging.getLogger(__name__)


FAILING_IN_A_ROW = 3  # failures without a success before an add-on shows "Error"


ADDON_BUDGET = {"low": 0.0, "high": 600.0}  # SourceRegistry's limits for its own budget


@dataclass(frozen=True)
class _OwnLimit:
    """A row of an add-on's settings form for one of its own limits."""

    name: str  # its field in ``Limits``, and on the form
    setting: str  # the installation's, in [delivery]
    label: str
    unit: str
    spoken: str
    whole: bool
    low: int
    help: str
    transfer: bool = False  # stored on the source, rather than its API pacing limits


ADDON_LIMITS = (
    _OwnLimit(
        "requests_per_second",
        "addon_requests_per_second",
        "Requests a second",
        "/s",
        "requests a second",
        False,
        0,
        "Requests sent to this add-on each second, for all users together. Raise it only for"
        " an add-on you run yourself. 0: no limit.",
    ),
    _OwnLimit(
        "request_burst",
        "addon_request_burst",
        "Requests at once",
        "requests",
        "requests",
        True,
        1,
        "How many requests may go at once after a quiet moment, before the rate above applies.",
    ),
    _OwnLimit(
        "audio_openings",
        "addon_audio_openings",
        "Songs opened at once",
        "songs",
        "songs",
        True,
        0,
        "Songs whose audio this add-on is asked for at the same time. The song being played"
        " never waits. 0: no limit.",
    ),
)


ADDON_TRANSFER_LIMITS = (
    _OwnLimit(
        "downloads",
        "addon_downloads",
        "Songs fetched at once",
        "songs",
        "songs",
        True,
        0,
        "Whole songs fetched from this add-on at the same time, for all users together."
        " Each counts until its transfer ends. Empty: Playback's setting applies. 0: no"
        " limit of its own, though a limit of the add-ons it shares with still applies.",
        transfer=True,
    ),
    _OwnLimit(
        "preparations",
        "addon_preparations",
        "New preparations at once",
        "songs",
        "songs",
        True,
        0,
        "Songs this add-on may be asked to prepare at the same time, when it hasn't"
        " confirmed their audio is ready. Empty: Playback's setting applies. 0: no limit of"
        " its own, though a limit of the add-ons it shares with still applies.",
        transfer=True,
    ),
)


# An add-on's "Advanced settings": its own time and limits, in place of the installation's.
ADDON_MORE = Group(
    "limits",
    "Time and limits",
    "An empty field uses Playback's setting. Each add-on has its own limits; add-ons with the"
    " same shared group label share their limits on fetched songs and new preparations, and"
    " the strictest applies.",
    more=True,
)


# The same for an add-on that is a catalog only: no audio, so its request limits alone.
ADDON_CATALOG_MORE = Group(
    "limits",
    "Time and request limits",
    "An empty field uses the Catalog page's request timeout or Playback's limits per add-on.",
    more=True,
)


# The limits that count for a catalog only: what is sent to it, not its audio.
CATALOG_LIMITS = ("requests_per_second", "request_burst")


MAX_ADDON_NAME = 100


NEEDS_SIGN_IN_WORDS = "Needs sign-in"  # an add-on that said its operator must sign in


RECENT_STARTS = USUAL_STARTS  # an add-on's latest attempts that the plan shows its speed from


# Where an add-on runs (its settings, and the form that adds one).
REACH_HELP = (
    "Where the add-on runs. An address on this machine or your local network is refused"
    " unless chosen here. In a container, the Docker host is on the local network."
)


def _identity_kept(applying: Any, chosen: str, declared: str | None) -> str:
    """The confirmed catalog identity a save of the catalog's add-on keeps (owner,
    2026-11-26: switching add-ons clears the confirmation): all of it for the same add-on;
    for another add-on only when that add-on declares the very identity confirmed - the
    move between add-ons of one catalog that the identity exists for -, else none, so the
    new add-on starts unconfirmed like a first choice instead of failing until confirmed."""
    confirmed = str(getattr(applying, "identity", ""))
    if getattr(applying, "kind", "") == "addon" and str(getattr(applying, "addon", "")) == chosen:
        return confirmed
    return confirmed if confirmed and declared == confirmed else ""


def _names_addon(catalog: Any, name: str) -> bool:
    """Whether catalog settings are the catalog of the add-on named ``name``."""
    return catalog is not None and catalog.kind == "addon" and getattr(catalog, "addon", "") == name


class _Unfit(Exception):
    """A value a setting does not take: what to enter (its row), and the notice's rule."""

    def __init__(self, row: str, notice: str) -> None:
        super().__init__(row)
        self.row = row
        self.notice = notice


def _addon_value(
    item: Declared, stored: Any, sent: str, marks: Mapping[str, str] | None = None
) -> tuple[bool, Any]:
    """An add-on's declared setting as its form sent it: whether it differs from what the
    form showed (the stored value, else the add-on's default), and the value to keep, of
    the setting's kind (a switch on or off, a number a number; None: empty, the add-on's
    default). Raises :class:`_Unfit`."""
    # (Not plain: the form showed "kept", or the default - not the value.)
    plain = shown(item, stored, marks)
    showed = setting_text(stored) if stored is not None and plain else (item.default or "")
    if item.kind == "switch":  # a checkbox after a hidden "false" of the same name
        on = sent == "true"
        return on != (showed == "true"), on
    text = sent.strip()
    if not plain and text == KEPT:
        return False, stored
    if not text:
        return showed != "" or not plain, None
    if plain and text == showed:
        return False, stored  # as shown: kept as it is, whatever it holds
    if item.kind == "number":
        try:
            number = parse_number(text, whole=False)
        except Invalid as exc:
            raise _Unfit(str(exc), "must be a number.") from None
        try:
            same = plain and parse_number(showed, whole=False) == number
        except Invalid:
            same = False
        return not same, int(number) if float(number).is_integer() else number
    if item.kind == "select" and text not in dict(item.options) and text != (item.default or ""):
        raise _Unfit("Choose one of the listed values.", "must be one of the listed values.")
    return True, text


def _rate_limit(reason: str | None) -> bool:
    text = (reason or "").lower()
    return "429" in text or "rate limit" in text


def _row(problem: sections.Problem | None) -> str | None:
    return problem.row if problem else None


def _placed(ids: list[int], ordered: list[int]) -> list[int]:
    """``ids`` with the add-ons of ``ordered`` in its order, in the places they had among
    them; the others stay where they are."""
    chosen, moved = set(ordered), iter(ordered)
    return [next(moved) if source_id in chosen else source_id for source_id in ids]


def slow_after_row(prefix: str, general: float, text: str = "", **more: Any) -> dict[str, Any]:
    """An add-on's own "Slow after": empty, the installation's."""
    return _setting(
        id=f"{prefix}-slow-after",
        name="slow_after",
        kind="decimal",
        label="Slow after",
        spoken="times its usual time",
        unit="times usual",
        text=text,
        help="When another add-on has sent the song while this one is still trying, it counts"
        " as slow, toward its cooldown, once it is past its step's time and this many times its"
        " usual time to first audio. Give a higher value to one that is often a little late but"
        " works. Empty: Playback's setting applies.",
        default=f"Default {format_number(general)} times usual, from Playback",
        **more,
    )


def _setting(**values: Any) -> dict[str, Any]:
    """A row for the ``setting`` macro, with the keys a row may leave out."""
    row: dict[str, Any] = {
        "help": "",
        "unit": "",
        "spoken": "",
        "short": False,
        "locked": "",
        "problem": None,
        "modified": False,
        "restart": False,
        "saved": False,
        "default": "",
    }
    row.update(values)
    return row


def _slug(key: str) -> str:
    return "".join(ch if ch.isalnum() else "-" for ch in key.lower())


class AddonPages(DashboardCore):
    # --- add-ons ------------------------------------------------------------------------

    async def _addon(self, addon_id: int) -> StoredSource:
        for addon in await self._stored():
            if addon.id == addon_id:
                return addon
        raise Refused(PlainTextResponse("No such add-on.\n", 404, headers=HEADERS))

    def _env_list(self) -> str | None:
        """The variable that sets the add-on list, if the environment does."""
        return self.host.configured.from_environment.get("addons", {}).get("list")

    def _editable_list(self) -> None:
        variable = self._env_list()
        if variable is not None:
            raise Refused(
                PlainTextResponse(
                    f"The add-on list is set by the environment ({variable}); change it there.\n",
                    409,
                    headers=HEADERS,
                )
            )

    async def _owned(self, session: Session, conn: aiosqlite.Connection) -> None:
        """Any change in the dashboard makes the stored add-on list the one that applies."""
        assert self.saved is not None
        if "dashboard" not in await self.saved.section(ADDONS, conn):
            await self.saved.write(conn, ADDONS, {"dashboard": True}, session.username)
        self.addons_handed_back = False

    async def _load_marks(self, conn: aiosqlite.Connection | None = None) -> None:
        marks: dict[int, dict[str, str]] = {}
        if self.saved is not None:
            for key, item in (await self.saved.section(SHOWN, conn)).items():
                if key.isdigit() and isinstance(item.value, dict):
                    marks[int(key)] = {str(k): str(v) for k, v in item.value.items()}
        self._marks = marks

    async def _stored_marked(self) -> list[StoredSource]:
        """The stored add-ons with the marks of what their forms may show (``_marks``), read
        in one transaction: a save writes an add-on's settings and its marks in one, so a
        page never reads the settings of one save with the marks of another."""
        services = self.services
        if services is None:
            raise Refused(PlainTextResponse("Shijhon is starting.\n", 503, headers=HEADERS))
        async with services.store.transaction() as conn:
            addons = await services.sources.stored(conn)
            await self._load_marks(conn)
        return addons

    def _addon_version(self, addon: StoredSource) -> str:
        """What an add-on's settings form was made from - its address, network, settings,
        budget and the manifest's declared settings - keyed (secrets' values cannot be
        guessed from it): a form of another version is not saved."""
        check = self.checks.known(addon)
        declared = (
            [[d.key, d.kind, d.default, list(d.options)] for d in check.manifest.declared]
            if check is not None and check.manifest is not None
            else None
        )
        marks = self._marks.get(addon.id, {})
        own = dataclasses.astuple(addon.limits)
        content = [
            addon.name, addon.base_url, str(addon.reach), addon.settings, addon.budget, declared,
            marks, own, addon.downloads, addon.preparations, addon.capacity_group
        ]  # fmt: skip
        text = json.dumps(content, sort_keys=True, default=str)
        return hmac.new(self._form_key, text.encode(), hashlib.sha256).hexdigest()[:32]

    def _health(self, addon: StoredSource) -> dict[str, Any]:
        """Light and words: off; needing its operator to sign in (it said so: with its page
        for it, ``link``); the manifest unreachable; cooling down; failing (3 failures in a
        row without a success: one missing song is not an error); OK."""
        services = self.services
        check = self.checks.known(addon)
        found = services.sources.stats(addon.id) if services is not None else None
        until = services.sources.cooling_until(addon.id) if services is not None else None
        health: dict[str, Any] = {
            "light": "",
            "words": "Not checked yet",
            "code": None,
            "attention": False,
            "detail": "",
            "link": None,
            "state": "not_checked",  # the same in one word, for an agent's status
        }
        if not addon.enabled:
            return {**health, "light": "off", "words": "Off", "state": "off"}
        needs = services.sources.attention(addon.id) if services is not None else None
        if needs is not None:
            if self._catalog_only(addon):  # (not passed over: its catalog is asked as before)
                again = "shown so until its catalog answers again"
            elif until is not None:
                again = Markup("passed over until {}, then asked again").format(when(until))
            else:
                again = "asked again at the next play"
            return {
                **health,
                "light": "error",
                "words": NEEDS_SIGN_IN_WORDS,
                "attention": True,
                "link": needs.url,
                "detail": Markup("It said so at {}; {}.").format(when(needs.since), again),
                "state": "needs_sign_in",
            }
        if check is not None and check.error == NEEDS_SIGN_IN:  # (its manifest's answer)
            return {
                **health,
                "light": "error",
                "words": NEEDS_SIGN_IN_WORDS,
                "attention": True,
                "link": check.page,
                "detail": Markup("Its manifest said so at {}.").format(hm(check.at)),
                "state": "needs_sign_in",
            }
        if check is not None and check.error is not None:
            health.update(
                light="error",
                words="Manifest unreachable:",
                code=check.error,
                attention=True,
                detail=Markup("Checked {}").format(hm(check.at)),
                state="manifest_unreachable",
            )
        elif until is not None:
            health.update(
                light="cool",
                words=Markup("Cooling down until {}").format(when(until)),
                state="cooling_down",
            )
        elif (
            found is not None
            and found.failures_since_success >= FAILING_IN_A_ROW
            and not _rate_limit(found.last_failure)  # shown as cooling down while it lasts
        ):
            health.update(
                light="error",
                words="Error:",
                code=found.last_failure,
                attention=True,
                detail=Markup("{:,} failures in a row, the last at {}").format(
                    found.failures_since_success, when(found.last_failure_at or time.time())
                ),
                state="failing",
            )
        elif check is not None:
            health.update(light="ok", words="OK", state="ok")
        if found is not None and not health["detail"]:
            parts: list[Markup] = []
            if found.last_success_at is not None:  # its audio's first byte, not a link
                parts.append(Markup("Last audio delivered {}").format(when(found.last_success_at)))
            if found.successes or found.failures:
                parts.append(
                    Markup("{:,} found, {:,} failed since {}").format(
                        found.successes, found.failures, hm(self.started_at)
                    )
                )
            if found.last_failure and found.last_failure_at:
                parts.append(
                    Markup("last failure {}: {}").format(
                        when(found.last_failure_at), found.last_failure
                    )
                )
            health["detail"] = Markup("; ").join(parts)
        return health

    def _addon_rows(
        self,
        addon: StoredSource,
        form: dict[str, str] | None,
        problems: dict[str, sections.Problem],
        capacity: tuple[int, int] | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """The rows of an add-on's settings form: its name, its manifest's, then where it
        runs and its address; and those under its "Advanced settings": its time and its
        limits - of an add-on that is a catalog only, its request limits alone."""
        running = self.running or self.host.configured
        prefix = f"addon-{addon.id}"
        catalog_only = self._catalog_only(addon)
        if form is not None:
            budget_text = form.get("budget_seconds", "")
        else:
            budget_text = format_number(addon.budget) if addon.budget is not None else ""
        reach = form.get("reach", addon.reach) if form is not None else addon.reach
        total = format_number(running.delivery.budget_seconds)
        check = self.checks.known(addon)
        declared = check.manifest.declared if check is not None and check.manifest else ()
        rows: list[dict[str, Any]] = [
            _setting(
                id=f"{prefix}-name",
                name="name",
                kind="text",
                label="Name",
                text=form.get("name", addon.name) if form is not None else addon.name,
                max_length=MAX_ADDON_NAME,
                help="How the add-on is shown here and in the settings that choose one. A new"
                " name changes only that: its catalog, its songs and the settings that name it"
                " stay with it.",
                problem=_row(problems.get("name")),
            ),
            *(self._declared_row(addon, item, form, problems) for item in declared),
            _setting(
                id=f"{prefix}-reach",
                name="reach",
                kind="select",
                label="Network",
                options=list(REACHES.items()),
                chosen=reach,
                help=REACH_HELP,
                default="Default Internet",
                problem=_row(problems.get("reach")),
                modified=addon.reach != "public",
            ),
            _setting(
                id=f"{prefix}-manifest",
                name="manifest",
                kind="secret",
                label="Manifest URL",
                state=("set", f"at {host_of(addon.base_url)}"),
                help="The add-on's address. It often contains a key, so it is never shown."
                " Leave it empty to keep the current one.",
                problem=_row(problems.get("manifest")),
                clear_label="",
            ),
        ]
        more = [
            _setting(
                id=f"{prefix}-budget",
                name="budget_seconds",
                kind="decimal",
                label="Time for a download",
                spoken="seconds",
                unit="s",
                text=budget_text,
                help="How long this add-on has when nobody waits for the song: a download, or"
                " a song prepared ahead, when the add-ons are asked one at a time. Give more to"
                " one that prepares whole files first. Its time in a song's start is its step's,"
                " set in the plan above. Playlist imports give its catalog at least this long"
                " too. Empty: Playback's setting applies.",
                default=f"Default {total} s, from Playback",
                problem=_row(problems.get("budget_seconds")),
                modified=addon.budget is not None,
            ),
            slow_after_row(
                prefix,
                running.delivery.slow_after,
                form.get("slow_after", "")
                if form is not None
                else (format_number(addon.slow_after) if addon.slow_after is not None else ""),
                problem=_row(problems.get("slow_after")),
                modified=addon.slow_after is not None,
            ),
            *(self._limit_row(addon, limit, form, problems) for limit in ADDON_LIMITS),
            *(
                self._limit_row(
                    addon,
                    limit,
                    form,
                    problems,
                    effective=capacity[index] if capacity is not None else None,
                )
                for index, limit in enumerate(ADDON_TRANSFER_LIMITS)
            ),
            _setting(
                id=f"{prefix}-capacity-group",
                name="capacity_group",
                kind="text",
                label="Shared account or worker group",
                text=form.get("capacity_group", addon.capacity_group)
                if form is not None
                else addon.capacity_group,
                max_length=100,
                help="Give add-ons that use one account or worker the same label, at one"
                " address or at different ones: Shijhon can't tell that from the address. They"
                " then share their limits on fetched songs and new preparations, and the"
                " strictest applies. The label is not sent to the add-on.",
                default="Default none: each add-on has its own limits",
                problem=_row(problems.get("capacity_group")),
                modified=bool(addon.capacity_group),
            ),
        ]
        if catalog_only:  # (what is not shown is kept as it is: a save leaves it alone)
            # Its own time is a catalog's too: playlist imports wait that long for it.
            waits = format_number(running.catalog.timeout_seconds)
            timed = _setting(
                id=f"{prefix}-budget",
                name="budget_seconds",
                kind="decimal",
                label="Time for catalog answers",
                spoken="seconds",
                unit="s",
                text=budget_text,
                help="How long playlist imports wait for this add-on's catalog, when longer"
                " than the Catalog page's request timeout. Give more to a slow add-on. Empty:"
                " the request timeout applies.",
                default=f"Default {waits} s, from Catalog",
                problem=_row(problems.get("budget_seconds")),
                modified=addon.budget is not None,
            )
            more = [timed, *(row for row in more if row["name"] in CATALOG_LIMITS)]
        return rows, more

    def _step_numbers(self, addons: list[StoredSource]) -> dict[int, int]:
        """Each audio add-on's step of the plan, counted from 1 (``_audio``'s order)."""
        steps: dict[int, int] = {}
        before: StoredSource | None = None
        for addon in self._audio(addons):
            begins = before is None or addon.step != before.step
            steps[addon.id] = max(steps.values(), default=0) + (1 if begins else 0)
            before = addon
        return steps

    def _limit_row(
        self,
        addon: StoredSource,
        limit: _OwnLimit,
        form: dict[str, str] | None,
        problems: dict[str, sections.Problem],
        *,
        effective: int | None = None,
    ) -> dict[str, Any]:
        """One of the add-on's own limits on what Shijhon sends it; empty: the
        installation's (Playback, "Limits per add-on", or "Downloads and playlist
        preparation" for a transfer limit)."""
        running = self.running or self.host.configured
        own = getattr(addon if limit.transfer else addon.limits, limit.name)
        if form is not None:
            text = form.get(limit.name, "")
        else:
            text = format_number(own) if own is not None else ""
        shared = format_number(getattr(running.delivery, limit.setting))
        default = f"Default {counted(shared, limit.unit)}, from Playback"
        if limit.transfer:
            inherited = int(getattr(running.delivery, limit.setting))
            alone = own if own is not None else inherited
            effective = effective if effective is not None else alone

            def amount(value: int) -> str:
                return "no limit" if value == 0 else counted(str(value), limit.unit)

            # What applies: its own or Playback's, or a stricter one of the add-ons it
            # shares its limits with (at its address, or in its shared group).
            applies = f"In effect: {amount(effective)}"
            if effective != alone:
                applies += ", from the add-ons it shares limits with"
            default = f"Default {amount(inherited)}, from Playback. {applies}."
            if not addon.enabled:
                default = f"Default {amount(inherited)}, from Playback. Not in effect while off."
        return _setting(
            id=f"addon-{addon.id}-{_slug(limit.name)}",
            name=limit.name,
            kind="whole" if limit.whole else "decimal",
            label=limit.label,
            spoken=limit.spoken,
            unit=limit.unit,
            text=text,
            help=limit.help,
            default=default,
            problem=_row(problems.get(limit.name)),
            modified=own is not None,
        )

    def _declared_row(
        self,
        addon: StoredSource,
        item: Declared,
        form: dict[str, str] | None,
        problems: dict[str, sections.Problem],
    ) -> dict[str, Any]:
        name = f"setting.{item.key}"
        value = addon.settings.get(item.key)
        # A stored value is shown only when it cannot be a secret (``shown``): one stored
        # under an earlier declaration - a token whose manifest now offers choices, a key
        # declared a number - is kept and replaced, never rendered.
        plain = shown(item, value, self._marks.get(addon.id, {}))
        current = setting_text(value) if value is not None and plain else (item.default or "")
        shown_default = dict(item.options).get(item.default or "", item.default or "empty")
        row = _setting(
            id=f"addon-{addon.id}-s-{_slug(item.key)}",
            name=name,
            label=item.label,
            help=item.help,
            problem=_row(problems.get(name)),
            modified=value is not None and setting_text(value) != (item.default or ""),
            default=f"Default {shown_default}" if item.kind != "secret" else "",
        )
        if not representable(value):  # a list or table from the configuration file
            row.update(
                kind="mapping",
                text="Set in the configuration file as a list or a table: change it there."
                " It is not sent to the add-on (its own default applies).",
                default="",
            )
        elif item.kind == "secret":
            row.update(
                kind="secret",
                state=("set" if value else "unset", ""),
                clear_label="Remove" if value else "",
            )
        elif item.kind == "select":
            options = list(item.options)
            if plain and current and current not in dict(options):  # the manifest's default
                options.append((current, current))
            if not plain and KEPT not in dict(options):
                options.insert(0, (KEPT, "A stored value that is none of these (kept)"))
            if item.default is None:  # no default: a first option would be saved
                options.insert(0, ("", "The add-on's default"))
            chosen = current if plain else KEPT
            row.update(
                kind="select",
                options=options,
                chosen=form.get(name, chosen) if form is not None else chosen,
            )
        elif item.kind == "switch":
            on = (form.get(name) == "true") if form is not None else current == "true"
            row.update(kind="switch", checked=on)
        elif not plain:  # a number or a text not saved through this field: write-only
            row.update(
                kind="secret",
                state=("set", "(not shown: it was not entered in this field)"),
                clear_label="Remove",
            )
        else:
            row.update(
                kind="decimal" if item.kind == "number" else "text",
                text=form.get(name, "") if form is not None else current,
            )
        return row

    async def addons_page(
        self,
        request: Request,
        session: Session,
        *,
        form_for: int | None = None,
        form: dict[str, str] | None = None,
        problems: dict[str, sections.Problem] | None = None,
        add_error: str | None = None,
        add_code: str | None = None,
        stale: str | None = None,
        status_code: int = 200,
    ) -> Response:
        assert self.saved is not None
        await self.checks.check(await self._stored())
        # (Nothing waits from here to the rows: the marks are these add-ons'.)
        addons = await self._stored_marked()
        running = self.running or self.host.configured
        capacities = effective_capacity(
            addons, running.delivery.addon_downloads, running.delivery.addon_preparations
        )
        flash = self._flash_for(session, "addons")
        items: list[dict[str, Any]] = []
        audio = self._audio_ids(addons)
        steps = self._step_numbers(addons)
        choosing = await self._catalog_choosing()
        catalog = (await self._applying()).catalog
        in_use = running.catalog if self.services and self.services.catalog else None
        for addon in addons:
            check = self.checks.known(addon)
            mine = form_for == addon.id
            catalog_only = addon.id not in audio
            rows, more = self._addon_rows(
                addon,
                form if mine else None,
                problems or {} if mine else {},
                capacity=capacities.get(addon.id),
            )
            group = ADDON_CATALOG_MORE if catalog_only else ADDON_MORE
            _, fold = sections.folded([(group, more)])
            if flash is not None and flash.addon == addon.id and set(flash.keys):
                fold = dataclasses.replace(fold, open=True)  # (its time or limits saved now)
            items.append(
                {
                    "addon": addon,
                    "host": host_of(addon.base_url),
                    # Its place in the order audio is asked for (none: a catalog only).
                    "catalog_only": catalog_only,
                    "order": 0 if catalog_only else steps[addon.id],
                    "first": not catalog_only and audio.index(addon.id) == 0,
                    "last": not catalog_only and audio.index(addon.id) == len(audio) - 1,
                    "version": check.manifest.version if check and check.manifest else "",
                    "no_downloads": bool(check and check.manifest and not check.manifest.downloads),
                    "health": self._health(addon),
                    "rows": rows,
                    "more": fold,
                    "open": mine or bool(flash and flash.addon == addon.id),
                    "status": (
                        "Not saved"
                        if mine and problems
                        else flash.status
                        if flash and flash.addon == addon.id
                        else ""
                    ),
                    "manifest_error": check.error if check is not None else None,
                    "catalog": self._has_catalog(addon),
                    # Its catalog in use now, or chosen and connected after a restart.
                    "catalog_use": "running"
                    if _names_addon(in_use, addon.name)
                    else "chosen"
                    if _names_addon(catalog, addon.name)
                    else "",
                    # "Use its catalog": while no catalog is chosen, on one that is on.
                    "catalog_offer": choosing and addon.enabled and self._has_catalog(addon),
                    # Settings the add-on is not sent (lists or tables from the file).
                    "unsent": sorted(k for k, v in addon.settings.items() if not representable(v)),
                    "form_version": self._addon_version(addon),
                }
            )
        signing_in = sum(1 for item in items if item["health"]["words"] == NEEDS_SIGN_IN_WORDS)
        errors = sum(1 for item in items if item["health"]["light"] == "error") - signing_in
        cooling = sum(1 for item in items if item["health"]["light"] == "cool")
        owner = await self.saved.addons_owner()
        in_file = self.host.configured.addons
        # DASH and HLS links not played for want of ffmpeg.
        deliverer = self.services.deliverer if self.services is not None else None
        dash_off = deliverer.dash_off if deliverer is not None and deliverer.dash is None else None
        notices = []
        if form_for is not None and problems:
            edited = next((a for a in addons if a.id == form_for), None)
            labels = {
                row["name"]: (row["id"], row["label"])
                for item in items
                if item["addon"].id == form_for
                for row in [*item["rows"], *(r for _, rs in item["more"].groups for r in rs)]
            }
            notices = [
                (labels.get(k, ("", k))[0], labels.get(k, ("", k))[1], p.notice)
                for k, p in problems.items()
            ]
            title = f"{edited.name if edited else 'Add-on'} settings not saved"
        else:
            title = ""
        return await self._render(
            "addons.html",
            session=session,
            current="addons",
            status_code=status_code,
            items=items,
            audio=[item for item in items if not item["catalog_only"]],
            catalogs=[item for item in items if item["catalog_only"]],
            enabled=sum(1 for a in addons if a.enabled),
            errors=errors,
            cooling=cooling,
            signing_in=signing_in,
            notice_title=title,
            notices=notices,
            flash=flash,
            add_error=add_error,
            add_code=add_code,
            add_reach=(form or {}).get("reach", "public") if form_for is None else "public",
            reaches=list(REACHES.items()),
            reach_help=REACH_HELP,
            from_file=in_file is not None,
            env_list=self._env_list(),
            owner=owner,
            stale=stale,
            handed_back=self.addons_handed_back,
            dash_off=dash_off,
            plan=self._plan(addons, session),
            choosing=choosing,
            steps=await self._first_steps(addons, catalog.kind != plugin.NONE, bool(in_use)),
            demo_address=demo.MANIFEST,
            test=self._test_shown(session),
            # A test needs a catalog to search and an add-on that is on to ask.
            test_ready=bool(self.services and self.services.catalog)
            and any(item["addon"].enabled and not item["catalog_only"] for item in items),
            test_catalog=bool(self.services and self.services.catalog),
        )

    # --- a new installation's first steps -------------------------------------------------

    async def _first_steps(
        self, addons: list[StoredSource], chosen: bool, running: bool
    ) -> dict[str, bool] | None:
        """What a new installation's administrator has done of the three steps to music
        from outside the library - an add-on added, a catalog chosen (``chosen``; in use:
        ``running``), a test song played - or None once all three are done. An installation
        whose add-ons have delivered audio has played its song, test or not. Hidden for
        good once an administrator chose Don't show again."""
        assert self.saved is not None and self.services is not None
        done = await self.saved.section(FIRST_STEPS)
        if "hidden" in done:  # Don't show again
            return None
        played = "test_song" in done
        if not played:
            for addon in addons:
                stats = self.services.sources.stats(addon.id)
                if stats is not None and (
                    stats.successes or any(attempt.delivered for attempt in stats.recent)
                ):
                    played = True
                    break
        steps = {"addon": bool(addons), "catalog": chosen, "running": running, "song": played}
        return None if steps["addon"] and chosen and played else steps

    # --- the test song --------------------------------------------------------------------

    def _test_shown(self, session: Session) -> test_song.Result | None:
        """The session's last test, while it is kept."""
        now = time.time()
        for key, kept in list(self._tests.items()):
            if now - kept.at > test_song.KEPT_SECONDS:
                del self._tests[key]
        found: test_song.Result | None = self._tests.get(session.token_hash)
        return found

    async def addons_first_steps(self, request: Request, session: Session) -> Response:
        """Don't show again: the first steps are hidden for good, for every administrator."""
        assert self.saved is not None
        await self.saved.put(FIRST_STEPS, {"hidden": True}, session.username)
        log.info("dashboard: %s hid the first steps", printable(session.username))
        return self._see("/addons")

    async def addons_test_song(self, request: Request, session: Session) -> Response:
        """ "Play a test song": the catalog's first song for what was typed (or the result
        picked) goes through the add-ons' plan once, and the page shows how it went."""
        assert self.services is not None and self.saved is not None
        form: dict[str, str] = request.state.form
        term, pick = form.get("q", ""), form.get("pick", "")
        if not " ".join(term.split()) and not pick:
            self._tests.pop(session.token_hash, None)
            words = "Type a song's title, an artist or an album to test with."
            self._remember(session, Flash("addons", words=words, tone="error", part="test"))
            return self._see("/addons#test-song")
        async with self._testing:  # one at a time: a test is a play at the add-ons
            result = await test_song.play(self.services, term, pick)
        self._tests[session.token_hash] = result
        while len(self._tests) > 20:  # (each holds a song's first bytes)
            self._tests.pop(next(iter(self._tests)))
        log.info(
            "dashboard: %s played a test song: %s",
            printable(session.username),
            f"audio from {printable(result.addon)} after {result.seconds:.1f}s"
            if result.outcome == "played"
            else result.outcome.replace("_", " "),
        )
        if result.outcome == "played" and "test_song" not in await self.saved.section(FIRST_STEPS):
            await self.saved.put(FIRST_STEPS, {"test_song": True}, session.username)
        return self._see("/addons#test-song")

    async def addons_test_audio(self, request: Request, session: Session) -> Response:
        """The first bytes of the session's last test song, for the page's player (a
        browser asks for them in ranges)."""
        result = self._test_shown(session)
        if result is None or not result.audio:
            return PlainTextResponse("No test song to play.\n", 404, headers=HEADERS)
        if not hmac.compare_digest(result.id, request.path_params["result"]):
            # An older test's page: its audio went with the test that followed it.
            return PlainTextResponse("This test song was replaced.\n", 410, headers=HEADERS)
        audio, total = result.audio, len(result.audio)
        headers = {
            **HEADERS,
            "accept-ranges": "bytes",
            "content-type": result.content_type or "application/octet-stream",
        }
        asked = request.headers.get("range", "")
        if asked.startswith("bytes=") and "," not in asked:
            first_text, _, last_text = asked[6:].partition("-")
            try:
                if first_text:
                    first = int(first_text)
                    last = min(int(last_text), total - 1) if last_text else total - 1
                else:
                    first, last = max(0, total - int(last_text)), total - 1
            except ValueError:
                first, last = 0, -1
            if not 0 <= first <= last:
                headers["content-range"] = f"bytes */{total}"
                return Response(b"", 416, headers=headers)
            headers["content-range"] = f"bytes {first}-{last}/{total}"
            return Response(audio[first : last + 1], 206, headers=headers)
        return Response(audio, 200, headers=headers)

    async def _applying(self) -> Settings:
        """The settings as saved now: those the next start applies."""
        assert self.saved is not None
        saved = await self.saved.all()
        return effective(self.host.configured, saved, locked=self.host.locked)[0]

    async def _catalog_choosing(self) -> bool:
        """Whether no catalog is chosen and one can be chosen here (the environment sets
        neither the catalog nor its add-on): the Add-ons page offers each add-on's then."""
        env = self.host.locked.get("catalog", {})
        if "kind" in env or "addon" in env:
            return False
        return (await self._applying()).catalog.kind == plugin.NONE

    async def addon_catalog(self, request: Request, session: Session) -> Response:
        """ "Use its catalog" on the Add-ons page, while no catalog is chosen: the add-on's
        catalog is saved as the catalog, and Shijhon restarts to connect it - where nothing
        starts it again, the page says so and the restart banner offers how."""
        addon = await self._addon(int(request.path_params["addon"]))
        await self.checks.check([addon])
        if not await self._catalog_choosing():
            words = "Nothing changed: a catalog is chosen already. Change it on the Catalog page."
            self._remember(session, Flash("addons", words=words, tone="info"))
            return self._see(f"/addons#addon-{addon.id}")
        form = {"kind": "addon", "addon": addon.name, sections.SHOWN_KIND: "addon"}
        if "identity" not in self.host.locked.get("catalog", {}):
            applying = (await self._applying()).catalog
            declared = await self._addon_identity(addon.name)
            form["identity"] = _identity_kept(applying, addon.name, declared)
        _, written, _ = await self._save(session, "catalog", form, whole=False)
        if written is None:
            words = f"Nothing changed: {addon.name} doesn't supply a catalog Shijhon can use."
            self._remember(session, Flash("addons", words=words, tone="error"))
            return self._see(f"/addons#addon-{addon.id}")
        if self.host.can_restart:
            return await self._restart(session, f"{self.path}/catalog")
        words = (
            f"{addon.name}'s catalog is chosen. Apps show it once Shijhon restarts:"
            " restart it where it runs."
        )
        self._remember(session, Flash("addons", words=words))
        return self._see(f"/addons#addon-{addon.id}")

    async def _renamed(self, addon: StoredSource, name: str, naming: list[tuple[str, str]]) -> None:
        """After a rename: the settings that named it, saved with the new name, apply at
        once - the running catalog's (its catalog is the add-on's key, which the rename
        kept, so it is the same catalog: no restart waits)."""
        services, running = self.services, self.running
        if services is None or running is None or running.catalog.kind != "addon":
            return
        inner = getattr(services.catalog, "inner", services.catalog)
        if (
            getattr(running.catalog, "addon", "") == addon.name
            and isinstance(inner, AddonCatalog)
            and inner.addon_key == addon.key
        ):
            catalog = running.catalog.model_copy(update={"addon": name})
            self.running = running.model_copy(update={"catalog": catalog})
            inner.name = name
            if services.deliverer.settings.catalog_addon == addon.name:
                services.deliverer.settings.catalog_addon = name

    async def addon_add(self, request: Request, session: Session) -> Response:
        self._editable_list()
        assert self.store is not None and self.services is not None
        form: dict[str, str] = request.state.form
        url = form.get("manifest", "").strip()
        reach_name = form.get("reach", "public")

        async def refuse(message: str, code: str | None = None) -> Response:
            return await self.addons_page(
                request, session, form=form, add_error=message, add_code=code, status_code=400
            )

        if reach_name not in REACHES:
            return await refuse("Choose where the add-on runs.")
        if not url.lower().startswith(("https://", "http://")) or len(url) < 10:
            return await refuse("Enter a full URL starting with https:// or http://.")
        try:
            manifest = await fetch_manifest(
                url,
                Reach(reach_name),
                resolver=self.resolver,
                pace=self._pace,
            )
        except Busy as exc:  # not asked: its turn did not come, or it said to wait
            return await refuse("Nothing added: the add-on can't be asked right now.", str(exc))
        except ValueError as exc:
            return await refuse("Nothing added: no add-on answers at this address.", str(exc))
        name = manifest.name or httpx.URL(url).host or "Add-on"
        try:
            added = await self.services.sources.add(
                name,
                url,
                {},
                reach=Reach(reach_name),
                unique_name=True,
                also=functools.partial(self._owned, session),
            )
        except ValueError:
            return await refuse(f"Nothing added: an add-on named “{name}” is in the list already.")
        for addon in await self._stored():
            if addon.id == added:  # its manifest was read a moment ago: not asked for again
                self.checks.learn(addon, manifest)
        log.info("dashboard: %s added the add-on %s", printable(session.username), printable(name))
        words = (
            f"{name} added at the end of the list."
            if manifest.streams
            else f"{name} added under Catalog only."
        )
        if manifest.catalog and await self._catalog_choosing():
            words += " It supplies a catalog: press Use its catalog on its row to show it in apps."
            self._remember(session, Flash("addons", words=words))
            return self._see(f"/addons#addon-{added}")
        self._remember(session, Flash("addons", words=words))
        return self._see("/addons")

    async def addon_enabled(self, request: Request, session: Session) -> Response:
        self._editable_list()
        assert self.services is not None
        addon = await self._addon(int(request.path_params["addon"]))
        wanted = request.state.form.get("enabled") == "true"
        if wanted != addon.enabled:
            await self.services.sources.set_enabled(
                addon.id, wanted, also=functools.partial(self._owned, session)
            )
            log.info(
                "dashboard: %s turned the add-on %s %s",
                printable(session.username),
                printable(addon.name),
                "on" if wanted else "off",
            )
        return self._see(f"/addons#addon-{addon.id}")

    async def addon_check_again(self, request: Request, session: Session) -> Response:
        """The add-on's operator signed in again: it is no longer shown as needing sign-in,
        nor passed over for it, and its manifest is read again - nothing about the list
        changes (also one the environment sets)."""
        assert self.services is not None
        addon = await self._addon(int(request.path_params["addon"]))
        self.services.sources.answered(addon.id)
        self.checks.again(addon.id)
        log.info(
            "dashboard: %s said the add-on %s is signed in again",
            printable(session.username),
            printable(addon.name),
        )
        self._remember(session, Flash("addons", words=f"{addon.name} is asked again."))
        return self._see(f"/addons#addon-{addon.id}")

    async def addons_plan(self, request: Request, session: Session) -> Response:
        """The plan addon_plan.js saves after a change: its steps (each with its add-ons and
        its time), whether add-ons are asked which have the song ready, and when one that
        has takes over; answered as JSON. Every add-on asked for audio is in it once.
        Refused (the list changed meanwhile, or a value does not fit), the page reloads and
        its notice says so."""
        self._editable_list()
        assert self.services is not None
        refused = "Plan not saved: the add-ons changed meanwhile. Here it is as it is now."
        try:
            sent = json.loads(request.state.form.get("plan", ""))
            steps = [
                ([int(i) for i in step["addons"]], float(step["seconds"])) for step in sent["steps"]
            ]
            checks, handover = bool(sent["checks"]), float(sent["handover"])
        except (ValueError, TypeError, KeyError, RecursionError):  # (deeply nested JSON)
            steps, checks, handover = [], False, 0.0
        ids = self._audio_ids(await self._stored())
        listed = [source_id for addons, _ in steps for source_id in addons]
        fits = all(addons for addons, _ in steps) and all(
            ADDON_BUDGET["low"] < seconds <= ADDON_BUDGET["high"] for _, seconds in steps
        )
        if sorted(listed) != sorted(ids) or len(set(listed)) != len(listed) or not fits:
            self._remember(session, Flash("addons", words=refused, tone="error"))
            return JSONResponse({"saved": False}, 409, headers=HEADERS)
        # The settings first: one that does not fit refuses the plan before its steps are
        # saved, so nothing of it is.
        running = self.running or self.host.configured
        wanted = {"ready_checks": checks, "ready_handover_seconds": handover}
        env = self.host.locked.get("delivery", {})
        form = {
            key: ("true" if value else "false") if isinstance(value, bool) else format_number(value)
            for key, value in wanted.items()
            if key not in env and getattr(running.delivery, key) != value
        }
        if form:
            _, written, _ = await self._save(session, "delivery", form, whole=False)
            if written is None:
                self._remember(session, Flash("addons", words=refused, tone="error"))
                return JSONResponse({"saved": False}, 409, headers=HEADERS)
        try:
            await self.services.sources.arrange(steps, also=functools.partial(self._owned, session))
        except ValueError:  # an add-on removed meanwhile
            if form:  # (the two settings are saved and applied: say so)
                refused = (
                    "Plan's steps not saved: the add-ons changed meanwhile. Its ready checks "
                    "were saved. Here it is as it is now."
                )
            self._remember(session, Flash("addons", words=refused, tone="error"))
            return JSONResponse({"saved": False}, 409, headers=HEADERS)
        log.info("dashboard: %s changed the add-ons' plan", printable(session.username))
        return JSONResponse({"saved": True}, headers=HEADERS)

    def _plan(self, addons: list[StoredSource], session: Session) -> dict[str, Any] | None:
        """The plan for addon_plan.js: the add-ons asked for audio in their steps, each with
        its light and its recent starts."""
        audio = self._audio(addons)
        if not audio:
            return None
        running = self.running or self.host.configured
        delivery = running.delivery
        steps: list[dict[str, Any]] = []
        for index, addon in enumerate(audio):
            entry = self._plan_addon(addon)
            seconds = (
                addon.step_seconds if addon.step_seconds is not None else delivery.budget_seconds
            )
            if index and addon.step == audio[index - 1].step:
                steps[-1]["addons"].append(entry)
                steps[-1]["seconds"] = max(steps[-1]["seconds"], seconds)
            else:
                steps.append({"seconds": seconds, "addons": [entry]})
        env = self.host.locked.get("delivery", {})
        # The add-ons whose manifests declare the ready check (Shijhon's own extension).
        checking = [
            addon.name
            for addon in audio
            if (c := self.checks.known(addon))
            and c.manifest
            and "availability" in c.manifest.resources
        ]
        return {
            "steps": steps,
            "checking": checking,
            "count": len(audio),
            "wait": delivery.max_wait_seconds,
            "default": delivery.budget_seconds,
            "checks": delivery.ready_checks,
            "handover": delivery.ready_handover_seconds,
            "checks_locked": any(key in env for key in PLAN_SETTINGS),
            "action": f"{self.path}/addons/plan",
            "csrf": session.csrf,
            "readonly": self._env_list() is not None,
        }

    def _plan_addon(self, addon: StoredSource) -> dict[str, Any]:
        """One add-on of the plan: its light, and its latest starts - how many sent audio,
        and the middle of their times."""
        stats = self.services.sources.stats(addon.id) if self.services is not None else None
        recent = list(stats.recent)[-RECENT_STARTS:] if stats is not None else []
        times = [attempt for attempt in recent if attempt.delivered]
        usual = usual_seconds(stats)
        return {
            "id": addon.id,
            "name": addon.name,
            "light": (health := self._health(addon))["light"],
            # What it needs from its operator (it said so), shown instead of its speed; and
            # whether plays pass it over for it now (the plan's run leaves it out then).
            "attention": health["words"] if health["words"] == NEEDS_SIGN_IN_WORDS else None,
            "passed": self.services is not None
            and self.services.sources.passed_over_for_sign_in(addon.id),
            "off": not addon.enabled,
            "usual": None if usual is None else round(usual, 1),
            "played": len(times),
            "tried": len(recent),
        }

    async def addons_enabled(self, request: Request, session: Session) -> Response:
        """Every add-on on, or every one off."""
        self._editable_list()
        assert self.services is not None
        wanted = request.state.form.get("enabled") == "true"
        changes = {addon.id: wanted for addon in await self._stored() if addon.enabled != wanted}
        if changes:
            await self.services.sources.set_enabled_many(
                changes, also=functools.partial(self._owned, session)
            )
            log.info(
                "dashboard: %s turned every add-on %s",
                printable(session.username),
                "on" if wanted else "off",
            )
        words = "Every add-on is on." if wanted else "Every add-on is off."
        self._remember(session, Flash("addons", words=words))
        return self._see("/addons")

    async def addon_remove(self, request: Request, session: Session) -> Response:
        self._editable_list()
        assert self.services is not None
        addon = await self._addon(int(request.path_params["addon"]))

        async def also(conn: aiosqlite.Connection) -> None:
            await self._owned(session, conn)
            assert self.saved is not None
            await self.saved.write(conn, SHOWN, {str(addon.id): REMOVE}, session.username)

        await self.services.sources.remove(addon.id, also=also)
        self.checks.forget(addon.id)
        log.info(
            "dashboard: %s removed the add-on %s",
            printable(session.username),
            printable(addon.name),
        )
        self._remember(session, Flash("addons", words=f"{addon.name} removed."))
        return self._see("/addons")

    async def addon_settings(self, request: Request, session: Session) -> Response:
        self._editable_list()
        addon_id = int(request.path_params["addon"])
        # One save of an add-on at a time, each reading what the last one wrote: secrets a
        # move to another host removed must not come back with a save begun before it.
        async with self._addon_saves.hold(str(addon_id)):
            return await self._addon_settings(request, session, addon_id)

    async def _addon_settings(self, request: Request, session: Session, addon_id: int) -> Response:
        assert self.services is not None
        addon = await self._addon(addon_id)
        form: dict[str, str] = request.state.form
        problems: dict[str, sections.Problem] = {}
        if self.checks.known(addon) is None:  # e.g. after a move, or a restart: read it now
            await self.checks.check([addon])
        await self._load_marks()  # (this add-on's: no other save of it runs meanwhile)
        marks = dict(self._marks.get(addon.id, {}))  # as the form was made with; then kept
        marked = dict(marks)
        # A form made before a change of the add-on (a save, a move, another manifest) is
        # not saved: its fields may say what is no longer true (a secret shown as plain).
        # The manifest the version was checked with, kept for the whole save (a page loading
        # meanwhile may read it again).
        check = self.checks.known(addon)
        manifest = check.manifest if check is not None else None
        if not hmac.compare_digest(form.get("version", ""), self._addon_version(addon)):
            log.info(
                "dashboard: %s's settings form for %s was older than the add-on: not saved",
                printable(session.username),
                printable(addon.name),
            )
            return await self.addons_page(
                request, session, form_for=addon.id, stale=addon.name, status_code=409
            )

        def problem(name: str, row: str, notice: str) -> None:
            problems[name] = sections.Problem(row, notice)

        # Fields missing from the form are kept as they are (a page from before a change).
        budget: float | None = addon.budget
        keep_budget = "budget_seconds" not in form
        text = form.get("budget_seconds", "").strip()
        if not keep_budget:
            budget = None
        if text:
            try:
                budget = float(parse_number(text, whole=False))
                if not ADDON_BUDGET["low"] < budget <= ADDON_BUDGET["high"]:
                    raise Invalid("Enter a number above 0, up to 600.")
            except Invalid as exc:
                problem("budget_seconds", str(exc), "must be a number above 0, up to 600.")
        slow_after: float | None = addon.slow_after
        keep_slow_after = "slow_after" not in form
        text = form.get("slow_after", "").strip()
        if not keep_slow_after:
            slow_after = None
        if text:
            try:
                slow_after = float(parse_number(text, whole=False))
                if not 1 <= slow_after <= 10:
                    raise Invalid("Enter a number from 1 to 10.")
            except Invalid as exc:
                problem("slow_after", str(exc), "must be a number from 1 to 10.")
        own: dict[str, float | None] = dataclasses.asdict(addon.limits)
        for limit in ADDON_LIMITS:
            if limit.name not in form:
                continue  # not on the form sent: kept
            text = form[limit.name].strip()
            own[limit.name] = None  # empty: the installation's
            if not text:
                continue
            rule = f"a {'whole ' if limit.whole else ''}number from {limit.low} to {MAX_LIMIT}"
            try:
                value = parse_number(text, whole=limit.whole)
                if not limit.low <= value <= MAX_LIMIT:
                    raise Invalid(f"Enter {rule}.")
                own[limit.name] = value
            except Invalid:
                problem(limit.name, f"Enter {rule}.", f"must be {rule}.")
        transfers = {limit.name: getattr(addon, limit.name) for limit in ADDON_TRANSFER_LIMITS}
        for limit in ADDON_TRANSFER_LIMITS:
            if limit.name not in form:
                continue
            try:
                transfers[limit.name] = transfer_limit(form[limit.name])
            except Invalid as exc:
                rule = f"a whole number from 0 to {MAX_LIMIT}"
                problem(limit.name, str(exc), f"must be {rule}.")
        capacity_group = form.get("capacity_group", addon.capacity_group).strip()
        if len(capacity_group) > 100:
            problem(
                "capacity_group", "Enter at most 100 characters.", "must be at most 100 characters."
            )
        reach = form.get("reach", addon.reach)
        if reach not in REACHES:
            problem("reach", "Choose where the add-on runs.", "must be one of the listed places.")
        # Another name: only what people see changes (its key stays), and the settings
        # that name the add-on change with it - not one the environment sets.
        typed = form.get("name", addon.name)
        new_name = addon.name if typed == addon.name else typed.strip()  # (as the file wrote it)
        if new_name != addon.name:
            others = {item.name for item in await self._stored() if item.id != addon.id}
            assert self.saved is not None
            configured, locked = self.host.configured, self.host.locked
            found = sections.naming(configured, await self.saved.all(), locked, addon.name)
            fixed = list(sections.set_by_environment(configured, locked, found).values())
            rule = f"up to {MAX_ADDON_NAME} characters, on one line"
            if not new_name:
                problem("name", "Enter a name.", "is needed.")
            elif len(new_name) > MAX_ADDON_NAME or not new_name.isprintable():
                problem("name", f"Enter {rule}.", f"must be {rule}.")
            elif new_name in others:
                problem("name", "Another add-on has this name. Choose another.", "is taken.")
            elif fixed:
                variables = ", ".join(fixed)
                problem(
                    "name",
                    f"The environment names this add-on ({variables}). Change it there first.",
                    f"can't change: the environment names this add-on ({variables}).",
                )
        new_url = form.get("manifest", "").strip()
        if new_url and not new_url.lower().startswith(("https://", "http://")):
            problem(
                "manifest",
                "Enter a full URL starting with https:// or http://.",
                "must be a full URL starting with https:// or http://.",
            )
        fresh = None  # the manifest at the new address
        if not problems and (new_url or reach != addon.reach):
            try:
                fresh = await fetch_manifest(
                    new_url or addon.base_url,
                    Reach(reach),
                    resolver=self.resolver,
                    pace=self._pace,
                )
            except Busy as exc:  # not asked: its turn did not come, or it said to wait
                field_name = "manifest" if new_url else "reach"
                problem(
                    field_name,
                    f"The add-on can't be asked right now ({exc}). Try again in a moment.",
                    f"was not checked: the add-on can't be asked right now ({exc}).",
                )
            except ValueError as exc:
                field_name = "manifest" if new_url else "reach"
                problem(
                    field_name,
                    f"No add-on answers there ({exc}).",
                    f"can't be used: no add-on answers there ({exc}).",
                )
        declared = manifest.declared if manifest is not None else ()
        settings = dict(addon.settings)
        typed_secrets: set[str] = set()
        for item in declared:
            name = f"setting.{item.key}"
            stored = addon.settings.get(item.key)
            if not representable(stored):
                continue  # a list or a table from the file: no field on the form, kept
            if item.kind == "secret" or (
                item.kind in ("number", "text") and not shown(item, stored, marks)
            ):
                # A write-only row: what was typed replaces the value, and stays unshown.
                typed = form.get(name, "").strip()
                if typed and item.kind == "number":
                    try:
                        number = parse_number(typed, whole=False)
                        settings[item.key] = int(number) if float(number).is_integer() else number
                        typed_secrets.add(item.key)  # entered, unshown: kept at a move too
                        marked[item.key] = hidden_mark(settings[item.key])
                    except Invalid as exc:
                        problem(name, str(exc), "must be a number.")
                elif typed:
                    settings[item.key] = typed
                    typed_secrets.add(item.key)
                    marked[item.key] = hidden_mark(typed)
                elif form.get(name + sections.CLEAR) == "true":
                    settings.pop(item.key, None)
                    marked.pop(item.key, None)
                continue
            if name not in form:
                continue  # not on the form sent: kept
            try:
                changed, value = _addon_value(item, stored, form[name], marks)
            except _Unfit as exc:
                problem(name, exc.row, exc.notice)
                continue
            if not changed:
                continue  # only what was changed is saved: the rest stays as it was
            if value is None or setting_text(value) == (item.default or ""):
                settings.pop(item.key, None)  # the add-on's own default applies
                marked.pop(item.key, None)
            else:
                settings[item.key] = value
                marked[item.key] = mark(value)  # saved through its visible field
        # A new host must not receive the old one's secrets (keys, passwords): they go -
        # and so does whatever no manifest read says is plain - unless typed again here.
        # (What was typed into a write-only field goes along: it carries no mark, so the
        # new host's manifest cannot have it shown, whatever it declares.)
        moved = bool(new_url) and origin(new_url) != origin(addon.base_url)
        # (Plain: declared so, and a value the form shows - one it only keeps may be a secret.)
        plain = {
            item.key
            for item in declared
            if item.key in plain_keys(manifest, fresh)
            and shown(item, settings.get(item.key), marked)
        }
        dropped = sorted(set(settings) - plain - typed_secrets) if moved else []
        for key in dropped:
            settings.pop(key, None)
        marked = {key: value for key, value in marked.items() if key in settings}
        if problems:
            return await self.addons_page(
                request, session, form_for=addon.id, form=form, problems=problems, status_code=400
            )

        # The settings and the marks of which may be shown are saved together or not at all:
        # a secret typed here is never stored without its "not shown" mark. A new name and
        # the settings that name the add-on, too.
        renamed = new_name != addon.name
        naming: list[tuple[str, str]] = []

        async def also(conn: aiosqlite.Connection) -> None:
            await self._owned(session, conn)
            if marked != marks and self.saved is not None:
                await self.saved.write(
                    conn, SHOWN, {str(addon.id): marked or REMOVE}, session.username
                )
            if renamed:
                assert self.saved is not None
                naming[:] = await sections.rename_writes(
                    self.saved, conn, self.host.configured, self.host.locked,
                    addon.name, new_name, session.username,
                )  # fmt: skip

        # (What the settings that name it say is read, written and applied with no other
        # save of them under way.)
        async with contextlib.AsyncExitStack() as held:
            if renamed:
                for section in sorted({section for section, _ in sections.NAMING}):
                    await held.enter_async_context(self._section_saves.hold(section))
            try:
                await self.services.sources.update(
                    addon.id,
                    name=new_name if renamed else None,
                    base_url=new_url or None,
                    settings=settings,
                    reach=Reach(reach),
                    budget_seconds=None if keep_budget else budget,
                    clear_budget=not keep_budget and budget is None,
                    slow_after=None if keep_slow_after else slow_after,
                    clear_slow_after=not keep_slow_after and slow_after is None,
                    limits=Limits(**own),  # type: ignore[arg-type]  # (whole numbers where they are)
                    downloads=transfers["downloads"],
                    preparations=transfers["preparations"],
                    clear_downloads="downloads" in form and transfers["downloads"] is None,
                    clear_preparations=(
                        "preparations" in form and transfers["preparations"] is None
                    ),
                    capacity_group=capacity_group,
                    also=also,
                )
            except NameTaken:  # (added or renamed meanwhile)
                taken = True
            else:
                taken = False
                # (Its settings saved: perhaps its operator signed in - asked again.)
                self.services.sources.answered(addon.id)
                if renamed:  # (applied before another save of them may write)
                    await self._renamed(addon, new_name, naming)
        if taken:
            problem("name", "Another add-on has this name. Choose another.", "is taken.")
            return await self.addons_page(
                request, session, form_for=addon.id, form=form, problems=problems, status_code=400
            )
        if renamed:
            log.info(
                "dashboard: %s renamed the add-on %s to %s",
                printable(session.username),
                printable(addon.name),
                printable(new_name),
            )
        if fresh is not None:  # read a moment ago at its address: not asked for again
            self.checks.learn(await self._addon(addon.id), fresh)
        log.info(
            "dashboard: %s saved the add-on %s's settings%s",
            printable(session.username),
            printable(new_name),
            f"; its address is on another host: {len(dropped)} setting(s) removed"
            if dropped
            else "",
        )
        words = f"{addon.name} renamed to {new_name}." if renamed else ""
        if dropped:
            words += (" " if words else "") + (
                f"{new_name}'s address is on another host now. {len(dropped)} setting(s)"
                " that may be secret were removed, so they are not sent there. Enter them"
                " again below if the new address needs them."
            )
        # (Its time or limits changed: their "Advanced settings" is open on the next page.)
        before = {
            "budget_seconds": addon.budget,
            **dataclasses.asdict(addon.limits),
            "downloads": addon.downloads,
            "preparations": addon.preparations,
            "capacity_group": addon.capacity_group,
        }
        after = {
            "budget_seconds": budget if not keep_budget else addon.budget,
            **own,
            **transfers,
            "capacity_group": capacity_group,
        }
        self._remember(
            session,
            Flash(
                "addons",
                words=words,
                keys=tuple(key for key in before if before[key] != after[key]),
                addon=addon.id,
                status=Markup("Saved at {}").format(hm(time.time())),
                tone="info",
            ),
        )
        return self._see(f"/addons#addon-{addon.id}")

    async def addons_hand_back(self, request: Request, session: Session) -> Response:
        self._editable_list()
        assert self.saved is not None
        await self.saved.hand_back_addons(session.username)
        self.addons_handed_back = True
        log.info(
            "dashboard: %s handed the add-on list back to the configuration file",
            printable(session.username),
        )
        self._remember(
            session,
            Flash(
                "addons",
                words="The configuration file's add-on list applies after Shijhon restarts.",
            ),
        )
        return self._see("/addons")

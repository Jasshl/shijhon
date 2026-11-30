"""Diagnostics' "Copy report": a plain-text report to paste into a bug report (the GitHub
form's "What Diagnostics shows").

It is built from an allowlist of fields, never from free text: the versions, the database
schema, the kind of installation when it is known, the readiness results (fixed words),
each add-on's health state by number, and the recent warnings and errors as the kind of
message: the wording written at its logging call in Shijhon's source, checked at runtime,
with what it named left out - else only that there was one (``errors.kind``) - with
where, how often and when. Song, album and add-on names, folders, addresses and tokens
are in none of these. The full messages stay on the private Diagnostics page."""

from __future__ import annotations

import os
import time
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime

from shijhon.dashboard.errors import Recent
from shijhon.health import Report, Result

# Set by the image (docker) and the NixOS module (nixos); unset for other installations.
INSTALL_VARIABLE = "SHIJHON_INSTALL_KIND"
INSTALL_WORDS = {"docker": "Docker image", "nixos": "NixOS service"}
MOST_ERRORS = 20
# An add-on's health state (``AddonPages._health``) in the report's words.
ADDON_STATES = {
    "ok": "OK",
    "off": "Off",
    "not_checked": "Not checked yet",
    "needs_sign_in": "Needs its operator's sign-in",
    "manifest_unreachable": "Manifest unreachable",
    "cooling_down": "Cooling down",
    "failing": "Failing",
}


def install_kind() -> str:
    found = os.environ.get(INSTALL_VARIABLE, "").strip().lower()
    return INSTALL_WORDS.get(found, "not known (installed from source, or another way)")


def _utc(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%d %H:%M UTC")


def bug_report(
    *,
    version: str,
    navidrome_version: str | None,
    tested_with: str,
    schema: int,
    bundled: int,
    started: float,
    readiness: Report | None,
    addons: Sequence[str],
    errors: Iterable[Recent],
    now: float | None = None,
) -> str:
    """``addons``: each add-on's health state, in the plan's order (``ADDON_STATES``)."""
    now = time.time() if now is None else now
    hours = max(0.0, now - started) / 3600
    running = f"{hours:.0f} hours" if hours >= 2 else f"{hours * 60:.0f} minutes"
    navidrome = navidrome_version or "unknown (not answering)"
    if navidrome_version and navidrome_version != tested_with:
        navidrome += f" (Shijhon is tested with {tested_with})"
    lines = [
        "Shijhon diagnostics report",
        f"Made: {_utc(now)}",
        f"Shijhon: {version}",
        f"Navidrome: {navidrome}",
        f"Database schema: {schema}"
        + ("" if schema == bundled else f" (this Shijhon expects {bundled})"),
        f"Installed as: {install_kind()}",
        f"Running for: {running}",
        "",
    ]
    if readiness is not None:  # (its fixed words only: the server's details stay on the page)
        lines += Report(tuple(Result(r.key, r.state) for r in readiness.results)).lines()
    else:
        lines.append("Readiness: not known yet (Shijhon is starting).")
    lines += ["", f"Add-ons: {len(addons)}"]
    for number, state in enumerate(addons, 1):
        lines.append(f"  Add-on {number}: {ADDON_STATES.get(state, 'Unknown')}")
    kinds: dict[tuple[str, str], list[float]] = {}  # (where, kind) -> [last, times]
    for error in errors:
        found = kinds.setdefault((error.where, error.kind), [error.last, 0])
        found[0], found[1] = max(found[0], error.last), found[1] + error.times
    shown = sorted(kinds.items(), key=lambda item: item[1][0], reverse=True)[:MOST_ERRORS]
    lines += ["", f"Recent warnings and errors (last 24 hours): {len(shown) or 'none'}"]
    for (where, said), (last, count) in shown:
        times = f" ({count:.0f} times)" if count > 1 else ""
        lines.append(f"  {_utc(last)}{times} {where}: {said}")
    return "\n".join(lines) + "\n"

"""Diagnostics' "Copy report" (``dashboard/report.py``): built from an allowlist of fields
(review should-fix 2) - versions, the installation's kind when known, the readiness
results, add-ons' states by number, and recent warnings and errors as the kind of message
the code logged - so that no folder, song, add-on name, address or token gets in."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from shijhon.dashboard.errors import RecentErrors, registered
from shijhon.dashboard.report import INSTALL_VARIABLE, bug_report
from shijhon.health import Report, Result

NOW = 1_800_000_000.0
SRC = Path(__file__).resolve().parents[2] / "src" / "shijhon"


def site(path: str, wording: str) -> tuple[str, int]:
    """Where a real logging call with this wording is in Shijhon's source (file, line)."""
    file = SRC / path
    for number, line in enumerate(file.read_text().splitlines(), 1):
        if wording in line:
            return str(file), number
    raise AssertionError(wording)


def logged(*records: tuple[str, int, str, tuple[object, ...], tuple[str, int]]) -> RecentErrors:
    """Recent errors as the dashboard collects them, from log records made at the given
    call sites (a file and line; a test's own for text made at runtime)."""
    errors = RecentErrors(clock=lambda: NOW)
    for name, level, msg, args, (path, line) in records:
        errors.emit(logging.LogRecord(name, level, path, line, msg, args, None))
    return errors


HERE = (__file__, 1)


def report(**changes: object) -> str:
    gone = "rolled-back placeholders are not confirmed gone from %s"
    errors = logged(
        # An ordinary warning of the placeholder engine, at its real call: the release's
        # folder is named after its artist and title.
        ("shijhon.placeholders.engine", logging.ERROR, gone,
         ("_shijhon/Private Artist/Secret Album (2024)",), site("placeholders/engine.py", gone)),
        # A failure that names an add-on, its address and a song, its text made at runtime
        # (not a wording written at a call in Shijhon's source).
        ("shijhon.delivery.playback", logging.WARNING,
         "add-on My Home Box failed for Our Wedding Song: https://box.example.net/s?t=tok",
         (), HERE),
        ("shijhon.delivery.playback", logging.WARNING, "add-on %s failed for %r: %s",
         ("My Home Box", "Another Song", "timeout"), HERE),
    )  # fmt: skip
    given: dict = dict(
        version="1.2.3",
        navidrome_version="0.64.2",
        tested_with="0.64.2",
        schema=47,
        bundled=47,
        started=NOW - 3 * 3600,
        readiness=Report(
            (
                Result("navidrome", "answering"),
                Result("library", "ready"),
                Result("writes", "purges", 'Scanner.PurgeMissing is "always".'),
                Result("catalog", "on"),
                Result("audio", "attention"),
            )
        ),
        addons=["ok", "off", "cooling_down", "needs_sign_in"],
        errors=errors.recent(),
        now=NOW,
    )
    given.update(changes)
    return bug_report(**given)


def test_the_report_holds_what_a_bug_report_needs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(INSTALL_VARIABLE, "docker")
    lines = report().splitlines()
    assert lines[0] == "Shijhon diagnostics report"
    for expected in (
        "Shijhon: 1.2.3",
        "Navidrome: 0.64.2",
        "Database schema: 47",
        "Installed as: Docker image",
        "Running for: 3 hours",
        "Ready: apps can use the library.",
        "  Add-on 1: OK",
        "  Add-on 2: Off",
        "  Add-on 3: Cooling down",
        "  Add-on 4: Needs its operator's sign-in",
        "Recent warnings and errors (last 24 hours): 2",
    ):
        assert expected in lines, expected
    assert any(line.startswith("  Catalog additions") and "Paused." in line for line in lines)
    joined = " ".join(" ".join(lines).split())
    assert "Next: Set Navidrome's Scanner.PurgeMissing to never" in joined
    assert "Placeholders: rolled-back placeholders are not confirmed gone from …" in joined
    assert "(2 times) Playback: a warning, its wording kept on the Diagnostics page" in joined


def test_what_messages_named_stays_out() -> None:
    """Review should-fix 2's two cases: a release-folder warning and a named add-on's
    failure; and the server's details (Diagnostics only)."""
    text = report()
    for private in (
        "Private Artist", "Secret Album", "My Home Box", "Wedding", "Another Song",
        "box.example.net", "tok", 'is "always"',
    ):  # fmt: skip
        assert private not in text, private


def test_the_versions_and_installation_when_they_differ_or_are_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(INSTALL_VARIABLE, raising=False)
    text = report(navidrome_version="0.70.0", schema=46, readiness=None, errors=[])
    assert "Navidrome: 0.70.0 (Shijhon is tested with 0.64.2)" in text
    assert "Database schema: 46 (this Shijhon expects 47)" in text
    assert "Installed as: not known" in text
    assert "Readiness: not known yet" in text
    assert "Recent warnings and errors (last 24 hours): none" in text
    monkeypatch.setenv(INSTALL_VARIABLE, "nixos")
    assert "Installed as: NixOS service" in report(navidrome_version=None)
    assert "Navidrome: unknown (not answering)" in report(navidrome_version=None)
    assert "Add-on 1: Unknown" in report(addons=["something new"])


def test_the_private_page_keeps_the_whole_message() -> None:
    gone = "rolled-back placeholders are not confirmed gone from %s"
    (error,) = logged(
        ("shijhon.x", logging.WARNING, gone, ("_shijhon/A/B",),
         site("placeholders/engine.py", gone)),
    ).recent()  # fmt: skip
    assert error.message == gone % "_shijhon/A/B"
    assert error.kind == "rolled-back placeholders are not confirmed gone from …"


def test_only_wordings_written_at_their_call_are_exported() -> None:
    """Delta review should-fix 5: the wording must be the literal at the record's own call
    in Shijhon's source - a constant from elsewhere, text made at runtime, or a call outside
    Shijhon is kept private, whatever the logger is called."""
    gone = "rolled-back placeholders are not confirmed gone from %s"
    path, line = site("placeholders/engine.py", gone)
    cases = [
        (gone, (path, line), True),
        (gone, (path, line + 40), False),  # (another line: not its call)
        ("rolled-back placeholders are not confirmed gone from _shijhon/X", (path, line), False),
        (gone, HERE, False),  # (a test's call: not Shijhon's source)
    ]
    for msg, (where_, number), exported in cases:
        record = logging.LogRecord("shijhon.y", logging.WARNING, where_, number, msg, ("x",), None)
        assert registered(record) == exported, (msg, number)


def test_the_source_is_read_when_a_report_is_made_not_when_logged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Second delta review nit: recording a warning reads no source file (the emitting
    thread may be the event loop); the kind is worked out when a report is made."""
    from shijhon.dashboard import errors as module

    module._wordings.cache_clear()
    gone = "rolled-back placeholders are not confirmed gone from %s"
    collected = logged(
        ("shijhon.x", logging.WARNING, gone, ("_shijhon/A",), site("placeholders/engine.py", gone)),
        ("shijhon.y", logging.ERROR, "made at runtime", (), HERE),
        ("shijhon.z", logging.CRITICAL, "made at runtime too", (), HERE),
    )  # fmt: skip
    assert module._wordings.cache_info().currsize == 0  # (nothing read while logging)
    kinds = {error.where: error.kind for error in collected.recent()}
    assert kinds["x"] == "rolled-back placeholders are not confirmed gone from …"
    assert kinds["y"] == "an error, its wording kept on the Diagnostics page"
    assert kinds["z"] == "a critical error, its wording kept on the Diagnostics page"

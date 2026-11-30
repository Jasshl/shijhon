from __future__ import annotations

import logging
from pathlib import Path

import pytest
from pydantic import ValidationError

from shijhon.cli import main
from shijhon.config import load_settings
from shijhon.log import RedactingFilter, redact


def test_toml_env_and_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "shijhon.toml"
    config.write_text('[navidrome]\nurl = "http://navidrome.test:4533"\nuser = "svc"\n')
    monkeypatch.setenv("SHIJHON_NAVIDROME__USER", "from-env")
    settings = load_settings(config, state_dir=tmp_path)
    assert settings.navidrome.url == "http://navidrome.test:4533"
    assert settings.navidrome.user == "from-env"
    assert settings.state_dir == tmp_path


def test_password_file(tmp_path: Path) -> None:
    secret = tmp_path / "pw"
    secret.write_text("s3cret\n")
    settings = load_settings(None, navidrome={"password_file": secret})
    assert settings.navidrome.service_password() == "s3cret"


def test_artist_participations_matches_the_navidrome_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert load_settings(None).navidrome.artist_participations is False
    config = tmp_path / "participations.toml"
    config.write_text("[navidrome]\nartist_participations = true\n")
    assert load_settings(config).navidrome.artist_participations is True
    monkeypatch.setenv("SHIJHON_NAVIDROME__ARTIST_PARTICIPATIONS", "false")
    assert load_settings(config).navidrome.artist_participations is False


@pytest.mark.parametrize(
    ("given", "folder"),
    [("_shijhon", "_shijhon"), ("./x", "x"), ("x/", "x"), ("a//b/./c", "a/b/c"), ("./a/b", "a/b")],
)
def test_the_placeholder_folder_is_kept_as_its_parts(given: str, folder: str) -> None:
    """What is a placeholder is told by this prefix of its library path: "./x" would match
    no path (its placeholders taken for owned songs)."""
    assert load_settings(None, placeholders={"folder": given}).placeholders.folder == folder


@pytest.mark.parametrize("folder", ["/abs", "../outside", "", ".", "./", "x/../..", "./."])
def test_placeholder_folder_must_stay_inside_library(folder: str) -> None:
    with pytest.raises(ValueError):
        load_settings(None, placeholders={"folder": folder})


def test_delivery_wait_settings() -> None:
    delivery = load_settings(None).delivery
    assert delivery.max_wait_seconds == 30.0 and delivery.cooldown_timeouts == 2
    assert (delivery.ready_checks, delivery.ready_handover_seconds) == (False, 4.5)
    with pytest.raises(ValueError, match="max_wait_seconds"):
        load_settings(None, delivery={"budget_seconds": 9.0, "max_wait_seconds": 5.0})
    for refused in (
        {"cooldown_timeouts": 0},
        {"ready_handover_seconds": -1},
        {"ready_handover_seconds": 601},
    ):
        with pytest.raises(ValueError):
            load_settings(None, delivery=refused)
    # An add-on starts together with the one before it only when asked.
    (addon,) = load_settings(None, addons=[{"name": "A", "base_url": "https://a.example"}]).addons
    assert addon.with_previous is False


def test_a_wait_cap_below_the_budget_is_refused_at_startup(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """One clear line naming both settings, no traceback and no secrets."""
    config = tmp_path / "shijhon.toml"
    config.write_text(
        '[navidrome]\npassword = "hunter2"\n[delivery]\nbudget_seconds = 9\nmax_wait_seconds = 5\n'
    )
    with pytest.raises(SystemExit) as stopped:
        main(["--config", str(config), "serve"])
    assert stopped.value.code == 2
    err = capsys.readouterr().err
    assert err.startswith("shijhon: configuration error in delivery: delivery.max_wait_seconds")
    assert "(5 s) is below a step's time delivery.budget_seconds (9 s)" in err
    assert "hunter2" not in err and "Traceback" not in err


def test_a_dash_quality_range_whose_first_end_is_above_its_second_is_refused() -> None:
    with pytest.raises(ValueError, match=r"dash_quality_from \(320\) is above"):
        load_settings(None, delivery={"dash_quality_from": "320", "dash_quality_to": "128"})
    with pytest.raises(ValueError, match="dash_quality_from"):
        load_settings(None, delivery={"dash_quality_from": "lossless", "dash_quality_to": 320})
    same = load_settings(None, delivery={"dash_quality_from": 192, "dash_quality_to": 192})
    assert (same.delivery.dash_quality_from, same.delivery.dash_quality_to) == ("192", "192")
    default = load_settings(None).delivery
    assert (default.dash_quality_from, default.dash_quality_to) == ("any", "lossless")


def test_redact_removes_credentials_and_url_paths() -> None:
    line = "GET /rest/stream?u=bob&t=abc123&s=salt9&id=1 via https://user:pw@cdn.example/a/b?sig=x"
    cleaned = redact(line)
    for secret in ("abc123", "salt9", "pw@", "/a/b", "sig=x"):
        assert secret not in cleaned
    assert "u=bob" in cleaned
    assert "https://cdn.example/…" in cleaned


def test_filter_redacts_formatted_records() -> None:
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "p=%s", ("hunter2",), None)
    RedactingFilter().filter(record)
    assert "hunter2" not in record.getMessage()


def test_formatter_redacts_tracebacks() -> None:
    from shijhon.log import RedactingFormatter

    try:
        raise RuntimeError(
            "HTTP 500 for url 'http://navidrome.test:4533/rest/startScan?u=svc&t=abc123&s=salt9'"
        )
    except RuntimeError:
        import sys

        record = logging.LogRecord("x", logging.ERROR, __file__, 1, "boom", (), sys.exc_info())
    text = RedactingFormatter("%(message)s").format(record)
    assert "abc123" not in text and "salt9" not in text and "startScan" not in text


# --- a record is one line, whatever clients send --------------------------------------


def test_escape_writes_control_characters_out() -> None:
    from shijhon.log import escape

    assert escape("Title\nwith\ttabs\r") == "Title\\nwith\\ttabs\\r"
    assert escape("\x1b[31mred\x00\x7f\x85") == "\\x1b[31mred\\x00\\x7f\\x85"
    separators = "line\u2028separator\u2029 and \u202eoverride\u2066"
    assert escape(separators) == "line\\u2028separator\\u2029 and \\u202eoverride\\u2066"
    assert (
        escape("Vi\u00f6l Ask - Kv\u00f3ld (\u65e5\u672c\u8a9e)")
        == "Vi\u00f6l Ask - Kv\u00f3ld (\u65e5\u672c\u8a9e)"
    )  # text stays
    assert escape("a\nb\x1b", keep="\n") == "a\nb\\x1b"


def test_a_clients_newline_cannot_start_a_log_record() -> None:
    """The access line of ``GET /rest/ping%0A<a forged record>`` with a newline in ``c``."""
    from shijhon.log import RedactingFormatter

    forged = "2026-09-30 12:00:00,000 INFO shijhon.dashboard: admin signed in"
    label = f"rest ping\n{forged} c=app\r\n{forged}"
    record = logging.LogRecord(
        "shijhon.access", logging.INFO, __file__, 1, "%s %s %s", (label, "GET", 200), None
    )
    RedactingFilter().filter(record)
    line = RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s").format(record)
    assert "\n" not in line and "\r" not in line
    assert "rest ping\\n2026-09-30" in line and "c=app\\r\\n2026" in line


def test_a_traceback_cannot_carry_a_forged_record() -> None:
    from shijhon.log import RedactingFormatter

    try:
        raise ValueError("no such title: x\n2026-09-30 12:00:00,000 INFO forged: record\x1b[2J")
    except ValueError:
        import sys

        record = logging.LogRecord("x", logging.ERROR, __file__, 1, "boom", (), sys.exc_info())
    text = RedactingFormatter("%(levelname)s %(message)s").format(record)
    first, *rest = text.split("\n")
    assert first == "ERROR boom" and len(rest) > 2
    assert all(line.startswith("  ") for line in rest)  # no line reads as a record
    assert "\x1b" not in text and "\\x1b[2J" in text


def test_recent_errors_keep_one_line() -> None:
    from shijhon.dashboard.errors import RecentErrors

    errors = RecentErrors()
    record = logging.LogRecord(
        "shijhon.views", logging.WARNING, __file__, 1, "search of %s failed", ("a\nb",), None
    )
    errors.emit(record)
    assert [e.message for e in errors.recent()] == ["search of a\\nb failed"]
    # A credential cut in two by a newline is removed whole, not shown from the cut on.
    cut = logging.LogRecord(
        "shijhon.proxy", logging.WARNING, __file__, 1, "%s failed", ("p=first\nSECOND",), None
    )
    errors.emit(cut)
    assert "SECOND" not in errors.recent()[0].message and "first" not in errors.recent()[0].message


def test_the_formatter_alone_keeps_a_message_on_one_line() -> None:
    """A handler with the formatter but not the filter (a log file of its own)."""
    from shijhon.log import RedactingFormatter

    record = logging.LogRecord(
        "shijhon.access", logging.INFO, __file__, 1, "%s %s", ("rest ping c=app\nforged", 200), None
    )
    assert RedactingFormatter("%(name)s: %(message)s").format(record) == (
        "shijhon.access: rest ping c=app\\nforged 200"
    )


@pytest.mark.parametrize("kind", ["missing", "directory", "invalid_toml", "unreadable", "non_utf8"])
def test_bad_config_files_are_refused_without_a_traceback_or_values(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from shijhon.cli import restart_problem

    config = tmp_path / "secret-config.toml"
    running = load_settings(None)
    error = {
        "missing": "FileNotFoundError",
        "directory": "IsADirectoryError",
        "invalid_toml": "TOMLDecodeError",
        "non_utf8": "UnicodeDecodeError",
        "unreadable": "PermissionError",
    }[kind]
    if kind == "directory":
        config.mkdir()
    elif kind == "invalid_toml":
        config.write_text('password = "private-token"\n[private-token')
    elif kind == "non_utf8":
        config.write_bytes(b'private-token = "\xff"')
    elif kind == "unreadable":

        def refused(*args: object, **kwargs: object) -> None:
            raise PermissionError("private-token")

        monkeypatch.setattr(Path, "open", refused)
    with pytest.raises(SystemExit) as stopped:
        main(["--config", str(config), "serve"])
    assert stopped.value.code == 2
    assert capsys.readouterr().err == (
        f"shijhon: configuration error: the configuration file cannot be read ({error})\n"
    )
    assert restart_problem(config, running) == f"the configuration file cannot be read ({error})"


def test_a_removed_fill_setting_left_in_the_file_is_named_at_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``[fill]`` refuses keys it does not have (the settings removed on 2026-11-26 among
    them), so a leftover is reported by its name instead of being ignored - from the file
    and from the environment alike."""
    config = tmp_path / "shijhon.toml"
    config.write_text('[fill]\nenabled = true\nlibrary_pass = "on"\nauto_min_songs = 3\n')
    with pytest.raises(SystemExit) as stopped:
        main(["--config", str(config), "serve"])
    assert stopped.value.code == 2
    err = capsys.readouterr().err
    assert "shijhon: configuration error in fill.library_pass: a setting that does not exist" in err
    assert "in fill.auto_min_songs: a setting that does not exist" in err
    config.write_text("[fill]\nenabled = false\nrefresh_track_lists = false\n")
    settings = load_settings(config)
    assert not settings.fill.enabled and not settings.fill.refresh_track_lists
    monkeypatch.setenv("SHIJHON_FILL__AUTO_PICK", "false")
    with pytest.raises(ValidationError, match=r"fill\.auto_pick"):
        load_settings(config)


def test_given_config_must_exist(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_settings(tmp_path / "missing.toml")


@pytest.mark.parametrize("level", ["debug", " WARNING ", "warn", "fatal", "NOTSET"])
def test_log_level_is_normalized(level: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SHIJHON_LOG_LEVEL", level)
    assert load_settings().log_level == level.strip().upper()


def test_unknown_log_level_is_a_configuration_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SHIJHON_LOG_LEVEL", "verbose")
    with pytest.raises(SystemExit) as stopped:
        main(["serve"])
    assert stopped.value.code == 2
    error = capsys.readouterr().err
    assert error.startswith("shijhon: configuration error in log_level:")
    assert "Traceback" not in error and "verbose" not in error


@pytest.mark.parametrize(
    "section,key,value",
    [
        ("server", "port", 0),
        ("server", "port", -1),
        ("server", "port", 65536),
        ("server", "credential_cache_seconds", -0.1),
        ("server", "credential_cache_seconds", float("inf")),
        ("server", "max_parsed_body_bytes", -1),
        ("navidrome", "library_id", 0),
        ("navidrome", "library_id", -1),
        ("navidrome", "timeout_seconds", 0),
        ("navidrome", "timeout_seconds", -1),
        ("navidrome", "timeout_seconds", float("nan")),
    ],
)
def test_core_settings_refuse_values_outside_their_bounds(
    section: str, key: str, value: int | float
) -> None:
    with pytest.raises(ValueError, match=key):
        load_settings(None, **{section: {key: value}})


def test_core_settings_accept_boundaries() -> None:
    for port in (1, 65535):
        settings = load_settings(
            None,
            server={"port": port, "credential_cache_seconds": 0, "max_parsed_body_bytes": 0},
            navidrome={"library_id": 1, "timeout_seconds": 0.01},
        )
        assert settings.server.port == port
        assert settings.server.credential_cache_seconds == 0
        assert settings.server.max_parsed_body_bytes == 0
        assert settings.navidrome.library_id == 1
        assert settings.navidrome.timeout_seconds == 0.01


@pytest.mark.parametrize(
    ("navidrome", "problem"),
    [
        ({"socket": "relative/nd.sock"}, "absolute"),
        ({"socket": "/run/nd.sock", "url": "https://navidrome.invalid"}, "http://"),
    ],
)
def test_a_navidrome_socket_is_an_absolute_path_with_an_http_url(
    navidrome: dict[str, str], problem: str
) -> None:
    with pytest.raises(ValidationError, match=problem):
        load_settings(None, navidrome=navidrome)
    settings = load_settings(None, navidrome={"socket": "/run/nd.sock", "url": "http://x.invalid"})
    assert str(settings.navidrome.socket) == "/run/nd.sock"

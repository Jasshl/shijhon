"""``shijhon check``: the running Shijhon's ``/health`` in words, with an exit status for
scripts (0 ready, 3 not yet, 1 no answer); and the readiness systemd is told of."""

from __future__ import annotations

import json
import os
import socket
import tempfile
from pathlib import Path
from typing import Any

import httpx
import pytest

from shijhon import cli


class Answers:
    """What ``/health`` answers, in turn (the last one again)."""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.urls: list[str] = []

    def __call__(self, url: str, timeout: float) -> tuple[int, bytes | None]:
        self.urls.append(url)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        status, body = answer
        return status, json.dumps(body).encode()


READY = {
    "status": "ready",
    "serving": True,
    "navidrome": "answering",
    "library": "ready",
    "writes": "allowed",
    "catalog": "off",
    "audio": "none",
}
PREPARING = {**READY, "status": "not ready", "library": "preparing"}


def run(monkeypatch: pytest.MonkeyPatch, answers: Answers, *args: str) -> int:
    monkeypatch.setattr(cli, "_fetch", answers)
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)
    with pytest.raises(SystemExit) as exited:
        cli.main(["check", *args])
    return int(exited.value.code or 0)


def test_ready(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    answers = Answers((200, READY))
    assert run(monkeypatch, answers) == 0
    assert answers.urls == ["http://127.0.0.1:8765/health"]  # (the default address)
    out = capsys.readouterr().out
    assert out.startswith("Ready: apps can use the library.\n")
    assert "  Catalog            Off. No catalog is chosen" in out


def test_not_ready_says_what_and_what_to_do(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(monkeypatch, Answers((503, PREPARING)), "--url", "http://[::1]:4533/") == 3
    out = capsys.readouterr().out
    assert out.startswith("Not ready: apps cannot use the library yet.\n")
    assert "Next: Wait a few minutes." in out


def test_an_older_navidrome_is_not_ready_though_apps_reach_the_library(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Deploy gates catch it: ``/health`` says "not ready" (503) and the exit status is 3."""
    older = {**READY, "status": "not ready", "version": "older"}
    assert run(monkeypatch, Answers((503, older))) == 3
    out = capsys.readouterr().out
    assert out.startswith("Not ready: apps can use the library, but a problem below needs")
    assert "Navidrome version  Too old." in out
    assert "Next: Update Navidrome to the version Shijhon is tested with" in out
    # (An answer that calls it ready is not Shijhon's own.)
    assert run(monkeypatch, Answers((200, {**older, "status": "ready"}))) == 1


def test_waiting_asks_again_until_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = Answers(httpx.ConnectError("refused"), (503, {"status": "starting"}),
                      (503, PREPARING), (200, READY))  # fmt: skip
    assert run(monkeypatch, answers, "--wait", "60") == 0
    assert len(answers.urls) == 4


def test_no_answer(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(monkeypatch, Answers(httpx.ConnectError("refused"))) == 1
    assert "Shijhon does not answer at http://127.0.0.1:8765/health (ConnectError)" in (
        capsys.readouterr().out
    )
    assert run(monkeypatch, Answers((404, {"detail": "no"}))) == 1


@pytest.mark.parametrize(
    ("server", "url"),
    [
        ('host = "0.0.0.0"\nport = 4600', "http://127.0.0.1:4600/health"),
        ('host = "::"\nport = 4600', "http://[::1]:4600/health"),
        ('host = "192.168.1.20"\nport = 4600', "http://192.168.1.20:4600/health"),
    ],
)
def test_the_address_comes_from_the_configuration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, server: str, url: str
) -> None:
    config = tmp_path / "shijhon.toml"
    config.write_text(f"[server]\n{server}\n")
    answers = Answers((200, READY))
    with pytest.raises(SystemExit) as exited:
        monkeypatch.setattr(cli, "_fetch", answers)
        cli.main(["--config", str(config), "check"])
    assert exited.value.code == 0 and answers.urls == [url]


def test_systemd_is_told_once_shijhon_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tempfile.mkdtemp(prefix="sd", dir="/tmp")  # (a socket path must be short)
    path = os.path.join(folder, "notify")
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as listener:
        listener.bind(path)
        monkeypatch.setenv("NOTIFY_SOCKET", path)
        assert cli.notify_ready() is True
        assert listener.recv(64) == b"READY=1"
    os.unlink(path)
    os.rmdir(folder)
    monkeypatch.delenv("NOTIFY_SOCKET")
    assert cli.notify_ready() is None  # (nothing asks: nothing done)
    monkeypatch.setenv("NOTIFY_SOCKET", "/nonexistent/notify")
    assert cli.notify_ready() is False  # (Server.startup tries again, then fails the start)


@pytest.mark.parametrize(
    ("status", "body", "code", "said"),
    [
        (503, {"status": "starting", "serving": True}, 3, "Not ready: Shijhon is starting."),
        (503, {"status": "maintenance"}, 1, "not with Shijhon's health answer"),
        (502, {"status": "not ready", "serving": True}, 1, "not with Shijhon's health answer"),
        (503, READY, 1, "not with Shijhon's health answer"),  # (status and fields disagree)
        (200, PREPARING, 1, "not with Shijhon's health answer"),
        (503, {**PREPARING, "library": None}, 1, "not with Shijhon's health answer"),
    ],
)
def test_an_answer_is_shijhons_only_when_it_holds_together(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: int,
    body: Any,
    code: int,
    said: str,
) -> None:
    """Review should-fix 4: Shijhon's own "starting" is not a missing service, and a proxy's
    error page is not Shijhon answering."""
    assert run(monkeypatch, Answers((status, body))) == code
    assert said in capsys.readouterr().out


@pytest.mark.parametrize("wait", ["nan", "inf", "-1"])
def test_the_wait_is_a_finite_time(monkeypatch: pytest.MonkeyPatch, wait: str) -> None:
    assert run(monkeypatch, Answers((200, READY)), "--wait", wait) == 2


def test_each_request_is_bounded_by_the_time_left(monkeypatch: pytest.MonkeyPatch) -> None:
    timeouts: list[float] = []
    answers = Answers((503, PREPARING))

    def fetch(url: str, timeout: float) -> tuple[int, bytes | None]:
        timeouts.append(timeout)
        return answers(url, timeout)

    clock = iter([0.0, 0.0, 3.5, 3.5, 3.5, 3.9, 3.9, 3.9, 4.5, 4.5, 4.5, 4.5])
    monkeypatch.setattr(cli.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(cli, "_fetch", fetch)
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)
    with pytest.raises(SystemExit) as exited:
        cli.main(["check", "--wait", "4"])
    assert exited.value.code == 3
    assert timeouts[0] == 4.0 and all(t <= 4.0 for t in timeouts)
    assert pytest.approx(timeouts[1]) == 0.5  # (the actual remainder, no floor above it)


class _SlowServer:
    """A loopback server answering after ``delay`` seconds, ``body`` (bytes)."""

    def __init__(self, delay: float, status: int, body: bytes) -> None:
        import threading
        import time
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                time.sleep(delay)
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def check(*args: str) -> int:
    with pytest.raises(SystemExit) as exited:
        cli.main(["check", *args])
    return int(exited.value.code or 0)


def test_a_cold_healthy_answer_within_the_usual_timeout() -> None:
    """Delta review should-fix 1: a single check waits the usual time (an answer after
    1.4 s is an answer)."""
    server = _SlowServer(1.4, 200, json.dumps(READY).encode())
    try:
        assert check("--url", server.url) == 0
    finally:
        server.close()


def test_a_short_wait_is_kept() -> None:
    import time

    server = _SlowServer(1.0, 200, json.dumps(READY).encode())
    try:
        started = time.monotonic()
        assert check("--url", server.url, "--wait", "0.3") == 1  # (no answer in time)
        assert time.monotonic() - started < 0.8
    finally:
        server.close()


def test_a_long_answer_is_not_shijhons(capsys: pytest.CaptureFixture[str]) -> None:
    """A misdirected address serving a large file: read up to the limit, then not Shijhon's."""
    server = _SlowServer(0, 200, b" " * (cli.BODY_LIMIT + 10) + json.dumps(READY).encode())
    try:
        assert check("--url", server.url) == 1
        assert "not with Shijhon's health answer" in capsys.readouterr().out
    finally:
        server.close()

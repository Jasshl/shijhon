"""The health answer's address and checks (``health.py``): one place for where Shijhon is
asked on its own machine, used by the service's route, ``shijhon check``, the Compose health
check (``python -m shijhon.health``) and setup.sh (through ``shijhon check``)."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from shijhon import health
from shijhon.health import HEALTH_PATH, health_path, probe_url, read_answer

REPO = Path(__file__).resolve().parents[2]
READY = {"status": "ready", "serving": True, "navidrome": "answering", "library": "ready",
         "writes": "allowed"}  # fmt: skip


@pytest.mark.parametrize(
    ("host", "url"),
    [
        ("0.0.0.0", "http://127.0.0.1:4600/health"),  # noqa: S104
        ("::", "http://[::1]:4600/health"),
        ("127.0.0.1", "http://127.0.0.1:4600/health"),
        ("192.168.1.20", "http://192.168.1.20:4600/health"),
    ],
)
def test_the_probe_address(host: str, url: str) -> None:
    assert probe_url(SimpleNamespace(host=host, port=4600)) == url


@pytest.mark.parametrize(
    ("prefix", "url"),
    [
        ("", "http://127.0.0.1:4600/health"),
        ("/music", "http://127.0.0.1:4600/music/health"),
        ("music/", "http://127.0.0.1:4600/music/health"),
        (None, "http://127.0.0.1:4600/health"),
    ],
)
def test_the_probe_adds_a_url_path_prefix_once(prefix: str | None, url: str) -> None:
    """Part C strips the prefix before the service routes, so the route stays bare and the
    probe built from the settings adds ``[server] path_prefix`` once (when it exists)."""
    server = SimpleNamespace(host="127.0.0.1", port=4600, path_prefix=prefix)
    assert probe_url(server) == url
    assert health_path(server) == HEALTH_PATH


@pytest.mark.parametrize(
    ("prefix", "expected"),
    [
        ("", ["health", "proxy", "proxy", "proxy"]),
        # Under a path prefix the route is matched once the prefix is taken off: the bare
        # path and anything else outside it are Shijhon's own "not found".
        ("/music", ["not found", "health", "not found", "not found"]),
    ],
)
def test_the_service_answers_its_health_at_the_bare_path_alone(
    prefix: str, expected: list[str]
) -> None:
    """The route itself (``ShijhonApp.__call__``): ``/health`` is answered after the path
    prefix is taken off, anything else goes to the proxy (or, outside the prefix, gets
    Shijhon's 404)."""
    import anyio

    from shijhon.app import ShijhonApp

    answered: list[str] = []

    async def health(scope: Any, send: Any) -> None:
        answered.append("health")

    async def proxy(scope: Any, receive: Any, send: Any) -> None:
        answered.append("proxy")

    async def send(message: Any) -> None:
        if message["type"] == "http.response.start":
            assert message["status"] == 404
            answered.append("not found")

    fake = SimpleNamespace(
        configured=SimpleNamespace(server=SimpleNamespace(host="127.0.0.1", port=1)),
        agents=None, _health=health, proxy=proxy, prefix=prefix,
    )  # fmt: skip

    async def call(path: str) -> None:
        scope = {"type": "http", "method": "GET", "path": path, "raw_path": path.encode()}
        await ShijhonApp.__call__(fake, scope, None, send)  # type: ignore[arg-type]

    for path in ("/health", "/music/health", "/healthz", "/rest/ping"):
        anyio.run(call, path)
    assert answered == expected


def test_compose_and_setup_ask_through_the_configuration() -> None:
    """The Compose file and setup.sh name no address of their own: the probe and the check
    read it from the configuration (``probe_url``)."""
    compose = (REPO / "packaging/compose.yaml").read_text()
    assert '"python", "-m", "shijhon.health", "--config", "/config/shijhon.toml"' in compose
    assert "/health" not in compose.split("healthcheck:")[1].split("interval:")[0]
    setup = (REPO / "setup.sh").read_text()
    assert "shijhon --config /config/shijhon.toml check --wait" in setup
    assert "/health" not in setup


def test_an_answer_is_read_only_when_it_holds_together() -> None:
    assert read_answer(200, READY).kind == "ready"
    preparing = {**READY, "status": "not ready", "library": "preparing"}
    assert read_answer(503, preparing).kind == "not ready"
    assert read_answer(503, {"status": "starting", "serving": True}).kind == "starting"
    for status, body in [
        (200, {"status": "starting", "serving": True}),
        (503, READY),
        (200, preparing),
        (503, {"status": "maintenance"}),
        (503, "<html>Bad gateway</html>"),
        (200, {**READY, "serving": "yes"}),
        (200, {k: v for k, v in READY.items() if k != "writes"}),
    ]:
        assert read_answer(status, body).kind == "foreign", (status, body)


class _Server:
    """A local HTTP server answering one status and body."""

    def __init__(self, status: int, body: Any) -> None:
        answer = json.dumps(body).encode()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.end_headers()
                self.wfile.write(answer)

            def log_message(self, *args: Any) -> None:
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.mark.parametrize(
    ("status", "body", "code"),
    [(200, READY, 0), (503, {**READY, "status": "not ready", "library": "preparing"}, 1),
     (503, {"status": "maintenance"}, 1),
     (200, {**READY, "padding": "x" * health.BODY_LIMIT}, 1)],  # (longer than an answer)
)  # fmt: skip
def test_the_compose_health_check(tmp_path: Path, status: int, body: Any, code: int) -> None:
    """``python -m shijhon.health --config``: the configuration's address, healthy only when
    apps can use the library."""
    server = _Server(status, body)
    try:
        config = tmp_path / "shijhon.toml"
        config.write_text(f'[server]\nhost = "0.0.0.0"\nport = {server.port}\n')
        assert health.main(["--config", str(config)]) == code
    finally:
        server.close()
    assert health.main(["--url", f"http://127.0.0.1:{server.port}/health"]) == 1  # (closed)

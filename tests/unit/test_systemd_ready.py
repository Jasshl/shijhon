"""Shijhon tells systemd it is ready once it answers (``Type=notify`` in the NixOS module),
also while Navidrome does not answer (its library readiness is ``/health``'s, apart); when
systemd cannot be told, the start fails after a few tries instead of pending forever
(review should-fix 7)."""

from __future__ import annotations

import asyncio
import os
import socket
import tempfile
from pathlib import Path

import httpx
import pytest
import uvicorn

from shijhon import cli
from shijhon.app import create_app
from shijhon.config import load_settings


async def lifespan_app(scope, receive, send) -> None:  # type: ignore[no-untyped-def]
    if scope["type"] == "lifespan":
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            else:
                await send({"type": "lifespan.shutdown.complete"})
                return


def server(app: object) -> cli.Server:
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_config=None, lifespan="on")
    return cli.Server(config)


def short_socket() -> tuple[str, str]:
    folder = tempfile.mkdtemp(prefix="sd", dir="/tmp")  # (a socket's path must be short)
    return folder, os.path.join(folder, "notify")


def test_an_undeliverable_notification_fails_the_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "NOTIFY_PAUSES", (0.05, 0.05, 0.05))
    monkeypatch.setenv("NOTIFY_SOCKET", "/nonexistent-shijhon/notify")
    started = server(lifespan_app)

    async def run() -> None:
        await asyncio.wait_for(started.serve(), timeout=10)

    asyncio.run(run())
    assert started.started and started.notify_failed  # it listened, then stopped


def test_a_notification_on_a_later_try_is_enough(monkeypatch: pytest.MonkeyPatch) -> None:
    folder, path = short_socket()
    monkeypatch.setattr(cli, "NOTIFY_PAUSES", (0.2, 0.2, 0.2))
    monkeypatch.setenv("NOTIFY_SOCKET", path)
    started = server(lifespan_app)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)

    async def run() -> None:
        async def bind_late() -> None:
            await asyncio.sleep(0.1)  # (the first try finds no socket)
            listener.bind(path)

        async def stop_when_told() -> None:
            listener.setblocking(False)
            while True:
                try:
                    assert listener.recv(64) == b"READY=1"
                    break
                except (BlockingIOError, OSError):
                    await asyncio.sleep(0.02)
            started.should_exit = True

        await asyncio.gather(started.serve(), bind_late(), stop_when_told())

    try:
        asyncio.run(asyncio.wait_for(run(), timeout=10))
    finally:
        listener.close()
        os.unlink(path)
        os.rmdir(folder)
    assert not started.notify_failed


def test_ready_while_navidrome_does_not_answer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A Navidrome run apart that does not answer yet: Shijhon itself starts and tells
    systemd, and ``/health`` says it is not ready."""
    library = tmp_path / "music"
    library.mkdir()
    (tmp_path / "password").write_text("not-used\n")
    with socket.socket() as probe:  # a port nothing listens on
        probe.bind(("127.0.0.1", 0))
        closed = probe.getsockname()[1]
    settings = load_settings(
        None,
        state_dir=tmp_path / "state",
        navidrome={
            "url": f"http://127.0.0.1:{closed}",
            "user": "shijhon",
            "password_file": tmp_path / "password",
            "library_path": library,
        },
    )
    folder, path = short_socket()
    monkeypatch.setenv("NOTIFY_SOCKET", path)
    started = server(create_app(settings))
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    listener.bind(path)
    listener.setblocking(False)
    health: list[int] = []

    async def run() -> None:
        async def when_told() -> None:
            while True:
                try:
                    assert listener.recv(64) == b"READY=1"
                    break
                except BlockingIOError:
                    await asyncio.sleep(0.05)
            port = started.servers[0].sockets[0].getsockname()[1]
            async with httpx.AsyncClient() as client:
                answer = await client.get(f"http://127.0.0.1:{port}/health", timeout=10)
            health.append(answer.status_code)
            started.should_exit = True

        await asyncio.gather(started.serve(), when_told())

    try:
        asyncio.run(asyncio.wait_for(run(), timeout=60))
    finally:
        listener.close()
        os.unlink(path)
        os.rmdir(folder)
    assert health == [503] and not started.notify_failed


def test_a_full_queue_at_systemd_never_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Delta review should-fix 4: the send never blocks the server's loop - the socket is
    non-blocking before anything is sent, and a full queue at systemd's end
    (``BlockingIOError``) is a try that failed, tried again after a pause."""
    calls: list[str] = []
    told = asyncio.Event()

    class Full:
        def __init__(self, *args: object) -> None:
            pass

        def __enter__(self) -> Full:
            return self

        def __exit__(self, *args: object) -> None:
            pass

        def setblocking(self, flag: bool) -> None:
            calls.append(f"blocking={flag}")

        def connect(self, address: str) -> None:
            calls.append("connect")

        def send(self, data: bytes) -> int:
            calls.append("send")
            if not calls.count("send") > 2:
                raise BlockingIOError(11, "Resource temporarily unavailable")
            told.set()
            return len(data)

    monkeypatch.setattr(cli, "_notify_socket", Full)
    monkeypatch.setenv("NOTIFY_SOCKET", "/run/systemd/notify")
    assert cli.notify_ready() is False
    assert calls[0] == "blocking=False" and calls.index("send") > 0
    monkeypatch.setattr(cli, "NOTIFY_PAUSES", (0.01, 0.01, 0.01))
    started = server(lifespan_app)

    async def run() -> None:
        async def stop_soon() -> None:
            await told.wait()
            started.should_exit = True

        await asyncio.gather(started.serve(), stop_soon())

    asyncio.run(asyncio.wait_for(run(), timeout=10))
    assert not started.notify_failed  # (told on the third try)

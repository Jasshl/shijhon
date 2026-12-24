"""Private song references, streaming and cleanup of temporary conversions."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import parse_qs

import anyio
import pytest

from shijhon.dashboard import preview, songs
from shijhon.dashboard.auth import Session
from shijhon.playlists.model import Connection


def test_song_link_requires_its_original_sign_in_and_an_actual_song_id(monkeypatch):
    env = SimpleNamespace(globals={})
    pages = songs.Pages(SimpleNamespace(dashboard=SimpleNamespace(env=env)))
    session = Session("hash", "listener", "csrf", 0, "owner")
    song = {"id": "sh.tr.demo.1", "artist": "Rook", "title": "Clouds"}
    key = pages.reference(session, song)
    assert pages.track(session, key).id == song["id"]
    assert pages.track(replace(session, token_hash="another"), key) is None
    assert pages.track(replace(session, user_id="another"), key) is None
    assert not pages.reference(replace(session, user_id=""), song)
    for bad in ("", "sh.ar.demo.1", "sh.al.demo.1", "https://example.test/clip.mp3", "../file"):
        assert not pages.reference(session, {**song, "id": bad})
    monkeypatch.setattr(songs, "ROW_SECONDS", -1)
    assert pages.track(session, key) is None


async def play(
    proxy, *, query=b"", headers=(), receive=anyio.sleep_forever, current=None, sent=None
):
    dashboard = SimpleNamespace(host=SimpleNamespace(proxy=proxy))
    connection = Connection(user_id="id", username="demo", token="token", salt="salt")
    response = preview.SongAudio(dashboard, connection, "recording", current=current)
    if sent is None:
        sent = []

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "scheme": "http",
        "method": "GET",
        "path": "/songs/key/preview",
        "headers": list(headers),
        "query_string": query,
    }
    await response(scope, receive, send)
    return sent


@pytest.mark.anyio
async def test_seek_relays_each_chunk_and_only_media_headers():
    sent = []
    seek = [(b"range", b"bytes=100-103"), (b"if-range", b'"song"')]

    async def proxy(scope, receive, send):
        assert scope["path"] == "/rest/stream" and not scope["query_string"]
        params = parse_qs((await receive())["body"])
        assert params[b"id"] == [b"recording"] and params[b"format"] == [b"raw"]
        assert all(pair in scope["headers"] for pair in seek)
        assert b"cookie" not in dict(scope["headers"])
        await send(
            {
                "type": "http.response.start",
                "status": 206,
                "headers": [
                    (b"content-type", b"video/mp4"),
                    (b"content-length", b"4"),
                    (b"content-range", b"bytes 100-103/9000"),
                    (b"set-cookie", b"secret=1"),
                    (b"cache-control", b"public"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": b"ab", "more_body": True})
        assert sent[-1]["body"] == b"ab" and sent[-1]["more_body"]
        await send({"type": "http.response.body", "body": b"cd"})

    await play(proxy, headers=[*seek, (b"cookie", b"session=1")], sent=sent)
    assert sent[0]["status"] == 206 and sent[-1]["body"] == b"cd"
    headers = dict(sent[0]["headers"])
    assert headers[b"cache-control"] == b"no-store" and b"set-cookie" not in headers
    assert headers[b"content-type"] == b"audio/mp4"
    assert headers[b"content-range"] == b"bytes 100-103/9000"
    assert headers[b"content-length"] == b"4"


@pytest.mark.anyio
@pytest.mark.parametrize("mime", [b"text/xml", b"application/json", b"audio/mpeg"])
async def test_api_errors_and_stale_tune_cards_never_reach_the_player(mime):
    async def proxy(scope, receive, send):
        await send(
            {"type": "http.response.start", "status": 200, "headers": [(b"content-type", mime)]}
        )
        await send({"type": "http.response.body", "body": b"private"})

    sent = await play(proxy, current=lambda: mime != b"audio/mpeg")
    assert sent[0]["status"] == 404 and sent[1]["body"] == b""


@pytest.mark.anyio
@pytest.mark.parametrize("disconnect", [True, False])
async def test_m4a_conversion_removes_the_local_input_on_failure_or_cancellation(
    disconnect, monkeypatch
):
    inputs = []
    data = b"\x00\x00\x00\x10ftypM4A xxxx"
    started = anyio.Event()

    async def receive():
        await started.wait()
        return {"type": "http.disconnect"}

    async def proxy(scope, receive, send):
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"audio/mp4")],
            }
        )
        await send({"type": "http.response.body", "body": data})

    async def interrupted(command, **kwargs):
        source = anyio.Path(command[command.index("-i") + 1])
        inputs.append(source)
        assert await source.read_bytes() == data
        assert "-t" not in command
        assert command[command.index("-protocol_whitelist") + 1] == "file"
        allowed = command[command.index("-format_whitelist") + 1].split(",")
        assert "asf" in allowed and not {"concat", "hls", "dash"}.intersection(allowed)
        assert command[command.index("-enable_drefs") + 1] == "0"
        assert command[command.index("-f") + 1] == "mov"
        if disconnect:
            started.set()
            await anyio.sleep_forever()
        raise OSError("conversion unavailable")

    monkeypatch.setattr(preview, "ffmpeg_path", lambda: "ffmpeg")
    monkeypatch.setattr(anyio, "run_process", interrupted)
    with anyio.fail_after(10):
        sent = await play(proxy, query=b"format=mp3", receive=receive)
    if disconnect:
        assert not sent
    else:
        assert sent[0]["status"] == 404
    assert len(inputs) == 1 and not await inputs[0].exists()

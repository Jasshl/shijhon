"""Private, seekable dashboard playback through the account's normal audio route.

Only the signed song or current Tune card chooses the recording. Keep the saved
sign-in, the music API's error bodies and its cookies away from the browser.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlencode

import anyio
from anyio.lowlevel import RunVar
from starlette.requests import Request
from starlette.responses import FileResponse, Response
from starlette.types import Message, Receive, Scope, Send

from shijhon.dashboard.core import HEADERS
from shijhon.delivery.dash import MAX_FILE_BYTES, ffmpeg_path
from shijhon.delivery.ranges import ByteRange
from shijhon.playlists.model import Connection
from shijhon.proxy.params import header

if TYPE_CHECKING:
    from shijhon.dashboard.app import Dashboard

PRIVATE = {**HEADERS, "referrer-policy": "no-referrer"}
_CONVERSIONS = RunVar[anyio.CapacityLimiter]("dashboard_audio_conversions")
_CONVERSION_SECONDS = 180
# FFmpeg probes the complete local file. Allow the music containers supported
# by imports, never a playlist, concatenation script or external input.
_FORMATS = (
    "aac,aiff,ape,asf,dsf,flac,matroska,webm,mov,mp4,m4a,3gp,3g2,mj2,"
    "mp3,mpc,mpc8,ogg,shn,tta,wav,wv"
)
_MEDIA_HEADERS = {
    b"content-length",
    b"accept-ranges",
    b"content-range",
    b"etag",
    b"last-modified",
}


async def _mp3(ffmpeg: str, source: Path, output: Path) -> bool:
    """A complete, indexed MP3 for browsers that reject the original codec."""
    async with await anyio.open_file(source, "rb") as audio:
        mp4 = (await audio.read(8))[4:8] == b"ftyp"
    # fmt: off
    command = [
        ffmpeg, "-nostdin", "-loglevel", "error", "-max_alloc", "67108864",
        "-threads", "1", "-filter_threads", "1", "-protocol_whitelist", "file",
        "-format_whitelist", _FORMATS, *(["-f", "mov", "-enable_drefs", "0"] if mp4 else []),
        "-i", str(source), "-map", "0:a:0", "-map_metadata", "-1", "-map_chapters", "-1",
        "-ac", "2", "-ar", "44100", "-c:a", "libmp3lame", "-b:a", "160k",
        "-fs", str(MAX_FILE_BYTES), "-f", "mp3", str(output),
    ]
    # fmt: on
    result = await anyio.run_process(command, stderr=subprocess.DEVNULL, check=False)
    return result.returncode == 0 and 0 < (await anyio.Path(output).stat()).st_size < MAX_FILE_BYTES


class SongAudio(Response):
    """Relay one request directly, including backpressure and disconnects on seeks."""

    def __init__(
        self,
        dashboard: Dashboard,
        connection: Connection,
        song: str,
        *,
        current: Callable[[], bool] | None = None,
    ) -> None:
        super().__init__(headers=PRIVATE)
        del self.headers["content-length"]
        self.dashboard = dashboard
        self.connection = connection
        self.song = song
        self.current = current

    async def _stream(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope)
        head = request.method == "HEAD"
        connection = self.connection
        body = urlencode(
            {
                "u": connection.username,
                "t": connection.token.get_secret_value(),
                "s": connection.salt.get_secret_value(),
                "v": "1.16.1",
                "c": "Shijhon",
                "id": self.song,
                # Asking for a conversion could add a catalog release to the library.
                "format": "raw",
            }
        ).encode()
        headers = [(b"accept-encoding", b"identity")]
        if not head:
            headers.extend(
                [
                    (b"content-type", b"application/x-www-form-urlencoded"),
                    (b"content-length", str(len(body)).encode()),
                ]
            )
        try:
            part = ByteRange.parse(request.headers.get("range"))
        except ValueError:
            part = None
        if part:
            headers.append((b"range", part.header().encode()))
            if validator := request.headers.get("if-range"):
                headers.append((b"if-range", validator.encode("latin-1")))

        first = True

        async def incoming() -> Message:
            nonlocal first
            if first:
                first = False
                return {"type": "http.request", "body": b"" if head else body, "more_body": False}
            return await receive()

        await self.dashboard.host.proxy(
            {
                "type": "http",
                "method": "HEAD" if head else "POST",
                "scheme": request.url.scheme,
                "http_version": "1.1",
                "path": "/rest/stream",
                "raw_path": b"/rest/stream",
                "query_string": body if head else b"",
                "headers": headers,
                "client": scope.get("client"),
                "server": scope.get("server"),
            },
            incoming,
            send,
        )

    async def _original(self, scope: Scope, receive: Receive, send: Send) -> None:
        refused = Response(status_code=404, headers=PRIVATE)
        started = False

        async def relay(message: Message) -> None:
            nonlocal started, refused
            if message["type"] == "http.response.start":
                status, headers = message["status"], message["headers"]
                kind = header(headers, b"content-type").split(";")[0].strip().lower()
                if kind == "video/mp4":
                    kind = "audio/mp4"
                if status == 416:
                    refused = Response(status_code=416, headers=PRIVATE)
                    if span := header(headers, b"content-range"):
                        refused.headers["content-range"] = span
                if (
                    status not in (200, 206)
                    or not (kind.startswith("audio/") or kind == "application/ogg")
                    or (self.current and not self.current())
                ):
                    bound.cancel()
                    return
                self.headers["content-type"] = kind
                self.raw_headers.extend(
                    (k.lower(), v) for k, v in headers if k.lower() in _MEDIA_HEADERS
                )
                started = True
                await send({**message, "headers": self.raw_headers})
            elif started:
                await send(message)

        with anyio.CancelScope() as bound:
            await self._stream(scope, receive, relay)
        if not started:
            await refused(scope, receive, send)

    async def _save(self, scope: Scope, receive: Receive, source: Path) -> bool:
        """Only for the codec fallback. A seekable input also handles trailing MP4 indexes."""
        complete = False
        size = 0
        length = ""
        async with await anyio.open_file(source, "wb") as file:

            async def write(message: Message) -> None:
                nonlocal complete, size, length
                if message["type"] == "http.response.start":
                    length = header(message["headers"], b"content-length")
                    if message["status"] != 200 or (
                        length
                        and (
                            not length.isdecimal()
                            or len(length) > 12
                            or int(length) > MAX_FILE_BYTES
                        )
                    ):
                        bound.cancel()
                    return
                chunk = message.get("body", b"")
                size += len(chunk)
                if size > MAX_FILE_BYTES:
                    bound.cancel()
                    return
                await file.write(chunk)
                complete = not message.get("more_body", False)

            with anyio.CancelScope() as bound:
                await self._original({**scope, "headers": []}, receive, write)
        return complete and size > 0 and (not length or size == int(length))

    async def _fallback(self, scope: Scope, receive: Receive, send: Send, ffmpeg: str) -> None:
        slots = _CONVERSIONS.get(None)
        if slots is None:
            slots = anyio.CapacityLimiter(2)
            _CONVERSIONS.set(slots)

        # A single reader watches for cancellation while queued, downloading,
        # converting and sending. The proxy also listens during its download.
        disconnected = anyio.Event()

        async def watch() -> None:
            while (await receive())["type"] != "http.disconnect":
                pass
            disconnected.set()
            tasks.cancel_scope.cancel()

        async def wait_for_disconnect() -> Message:
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(watch)
            async with slots, anyio.TemporaryDirectory() as folder:
                source, output = Path(folder) / "audio", Path(folder) / "song.mp3"
                ready = False
                try:
                    with anyio.move_on_after(_CONVERSION_SECONDS):
                        if await self._save(scope, wait_for_disconnect, source):
                            ready = await _mp3(ffmpeg, source, output)
                except OSError:
                    pass
                if ready and (not self.current or self.current()):
                    response: Response = FileResponse(
                        output, media_type="audio/mpeg", headers=PRIVATE
                    )
                else:
                    response = Response(status_code=404, headers=PRIVATE)
                await response(scope, receive, send)
            tasks.cancel_scope.cancel()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if Request(scope).query_params.get("format") != "mp3":
            await self._original(scope, receive, send)
        elif scope["method"] == "GET" and (ffmpeg := ffmpeg_path()):
            await self._fallback(scope, receive, send, ffmpeg)
        else:
            await Response(status_code=404, headers=PRIVATE)(scope, receive, send)

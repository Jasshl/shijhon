"""The client-facing proxy.

Everything is forwarded to Navidrome unchanged unless a handler for that Subsonic method
decides Shijhon has something to add or serve. Handlers ask for the caller's credentials
before doing any work; if Navidrome refuses them, the client gets Navidrome's own answer
to that check - what it would answer the request itself - instead of a forward that fails
a second time. A request Shijhon does not check is forwarded untouched.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import anyio
import httpx

from shijhon.proxy.auth import Caller, CheckFailed, CredentialChecker, Refusal
from shijhon.proxy.forwarding import Forwarding
from shijhon.proxy.params import (
    BODY_LIMIT,
    MAX_PARAMS,
    RestCall,
    body_kind,
    header,
    unreadable,
)
from shijhon.proxy.prefix import cookie_moved, relocated
from shijhon.proxy.prefix import mounted as under_mount
from shijhon.proxy.responses import music_send
from shijhon.proxy.timing import RequestTiming
from shijhon.proxy.upstream import (
    Receive,
    Report,
    Scope,
    Send,
    Upstream,
    read_body,
    relay,
    request_headers,
    response_headers,
    send_bytes,
    stream_request_body,
)

if TYPE_CHECKING:
    from shijhon.proxy.apps import ConnectedApps
    from shijhon.views.answers import LibraryAnswer

access_log = logging.getLogger("shijhon.access")
log = logging.getLogger(__name__)

CLOSE_SECONDS = 10.0  # the longest a request's kept resources take to close
_PARSED_INLINE = 256 * 1024  # a longer body's parameters are parsed in a worker thread
_LABEL_CLIENT = 64  # characters of a client's name in the access log
_LABEL_RANGE = 48  # ... and of the byte range a request asked for
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]
# A ready response: called with the ASGI receive/send pair.
Reply = Callable[[Receive, Send], Awaitable[None]]


@dataclass
class Forward:
    """Forward this (possibly rewritten) call to Navidrome."""

    call: RestCall


HandlerResult = Forward | Reply | None


class RequestContext:
    def __init__(
        self,
        checker: CredentialChecker,
        call: RestCall,
        scope: Scope,
        *,
        music_gate: MusicGate | None = None,
    ) -> None:
        self._checker = checker
        self._call = call
        self.scope = scope
        self._checked = False
        self._caller: Caller | None = None
        self._music_gate = music_gate
        self.bypass = False
        self._gate_failed: CheckFailed | None = None
        # What one handler keeps for a later one of the same request (a catalog song's
        # play, then its stream once committed), and what is closed when the request's
        # handlers are done - before its answer is sent: nothing kept outlives the request.
        self.kept: dict[str, Any] = {}
        self.closing = contextlib.AsyncExitStack()
        # Navidrome's own answer when the check found the credentials refused: the request
        # is answered with it, never forwarded to fail again.
        self.refusal: Refusal | None = None
        self._failed: CheckFailed | None = None
        # Set by a handler that leaves the request to Navidrome: what its answer is
        # reported to once Navidrome's status and headers are known (``send_stream``).
        self.reported: Callable[[int, list[tuple[bytes, bytes]]], Report | None] | None = None

    @property
    def head(self) -> bool:
        return self._call.http_method == "HEAD"

    async def caller(self) -> Caller | None:
        """The caller accepted by Navidrome and the configured music gate, once per
        request. None means no credentials, a native refusal (``refusal``), or no current
        library grant (``bypass``). ``CheckFailed`` means no trustworthy verdict."""
        if self._failed is not None:
            raise self._failed
        if not self._checked:
            try:
                # A cached username cannot prove that these credentials still belong
                # to the account whose current grants the music gate will resolve.
                verdict = await self._checker.check(self._call, fresh=self._music_gate is not None)
            except CheckFailed as exc:
                self._failed = exc
                if self._music_gate is not None:
                    self._gate_failed = exc
                raise
            self._caller = verdict if isinstance(verdict, Caller) else None
            self.refusal = verdict if isinstance(verdict, Refusal) else None
            # The gate may ask for this same credential proof. Mark it checked before
            # entering the gate; handlers receive no caller until the gate accepts it.
            self._checked = True
            if self._caller is not None and self._music_gate is not None:
                try:
                    self.bypass = not await self._music_gate(self._call, self)
                except CheckFailed as exc:
                    self._failed = self._gate_failed = exc
                    raise
        return None if self.bypass else self._caller

    async def close(self) -> None:
        """The request's handlers are done: what they kept is closed (also when canceled)."""
        self.kept.clear()
        with anyio.move_on_after(CLOSE_SECONDS, shield=True):
            try:
                await self.closing.aclose()
            except Exception as exc:  # the answer goes out all the same
                log.warning("closing a request's resources failed: %s", type(exc).__name__)


Handler = Callable[[RestCall, RequestContext], Awaitable[HandlerResult]]
# Work before any handler, on every parsed REST call (a release taken out comes back). A
# reply answers the request itself: no handler runs, and it is not forwarded (a use of a
# song a release change took out, a use that may not add a release back). The
# credentials' refusal still comes first.
Before = Callable[[RestCall, RequestContext], Awaitable["Reply | None"]]
MusicGate = Callable[[RestCall, RequestContext], Awaitable[bool]]
FinalLibraryAnswer = Callable[[RestCall, RequestContext], Awaitable["LibraryAnswer | None"]]
PathGate = Callable[[Scope], Awaitable[bool]]
# Intercepts a non-Subsonic path; returns True if it answered, False to forward.
PathInterceptor = Callable[[Scope, Receive, Send], Awaitable[bool]]


class ProxyApp:
    def __init__(
        self,
        upstream: Upstream,
        checker: CredentialChecker,
        *,
        max_parsed_body: int = 1024 * 1024,
        handlers: dict[str, Handler] | None = None,
        mounts: dict[str, ASGIApp] | None = None,
        path_interceptors: dict[str, PathInterceptor] | None = None,
        forwarding: Forwarding | None = None,
        prefix: str = "",
        navidrome_prefix: str = "",
    ) -> None:
        self.upstream = upstream
        self.checker = checker
        # The path this proxy is reached under at its public address ([server]
        # path_prefix; already taken off the requests it gets): where Navidrome's own
        # redirects, which it writes under its BaseURL, lead for the client.
        # ``navidrome_prefix``: Navidrome's BaseURL (the path of ``[navidrome] url``).
        self.prefix, self.navidrome_prefix = prefix, navidrome_prefix
        # Who the client is, for Navidrome: the headers every request takes there.
        self.forwarding = forwarding or Forwarding()
        self.max_parsed_body = max_parsed_body
        self.handlers: dict[str, Handler] = dict(handlers or {})
        self.mounts = dict(mounts or {})
        self.path_interceptors: dict[str, PathInterceptor] = dict(path_interceptors or {})
        # For Subsonic methods without a handler of their own (catalog IDs).
        self.fallback: Handler | None = None
        self.before: Before | None = None
        # Applied at the first handler's ctx.caller(), after credential acceptance.
        # No-op native routes need neither proof nor a library-grant lookup here.
        self.music_gate: MusicGate | None = None
        # The final selected-library adapter shares this request's lazy credential
        # proof and refusal. Upstream.library_answer remains available to view captures.
        self.final_library_answer: FinalLibraryAnswer | None = None
        self.path_gate: PathGate | None = None
        # The apps seen in requests (Diagnostics): told of each request, it only informs.
        self.apps: ConnectedApps | None = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1003})
            return
        timing = RequestTiming()
        tracking_send = timing.send(send)
        receive = timing.receive(receive)

        path: str = scope["path"]
        raw_path: bytes = scope.get("raw_path") or path.encode()
        label = ""
        native = False  # Navidrome's own API, answered (Connected apps)
        try:
            # httpx removes literal dot segments when it constructs the upstream URL.
            # Refuse them before any dispatch (also percent-encoded dots or separators
            # decoded by ASGI): no differently routed request may reach a silent file.
            if any(part in (".", "..") for part in path.split("/")):
                label = "http (ambiguous path)"
                await send_bytes(
                    music_send(scope["method"], list(scope["headers"]), tracking_send)
                    if path.startswith("/rest/")
                    else tracking_send,
                    400,
                    b"Ambiguous request path\n",
                    [(b"content-type", b"text/plain")],
                    head=scope["method"].upper() == "HEAD",
                )
                return
            for prefix, mounted in self.mounts.items():
                if path == prefix or path.startswith(prefix + "/"):
                    label = f"mount {prefix}"
                    scoped = under_mount(scope, self.forwarding.from_proxy)
                    await mounted(scoped, receive, tracking_send)
                    return
            # Everything below may reach Navidrome: with the client's address, and without
            # what an untrusted client claims about itself.
            if not await self.forwarding.settled():
                label = "http (starting)"
                await send_bytes(
                    music_send(scope["method"], list(scope["headers"]), tracking_send)
                    if path.startswith("/rest/")
                    else tracking_send,
                    503,
                    b"Navidrome is not answering yet\n",
                    [(b"content-type", b"text/plain"), (b"retry-after", b"5")],
                )
                return
            scope = self.forwarding.scope(scope)
            tracking_send = self._relocated(tracking_send)
            # The method as Navidrome gets it: the upstream client sends it in capitals, so
            # a "post" is a POST for Shijhon too (its form read, its audio intercepted).
            scope["method"] = str(scope["method"]).upper()
            # Navidrome routes escaped paths: %73tream is not its stream endpoint.
            # Match that same spelling while forwarding the original bytes unchanged.
            if raw_path.startswith(b"/rest/"):
                label = await self._rest(scope, receive, tracking_send)
                return
            label = "http /" + path.lstrip("/").split("/", 1)[0]
            native = _native_operation(scope, raw_path)
            if self.path_gate is not None and not await self.path_gate(scope):
                await self._forward_raw(scope, receive, tracking_send)
                return
            for prefix, intercept in self.path_interceptors.items():
                if raw_path.startswith(prefix.encode()) and await intercept(
                    scope, receive, tracking_send
                ):
                    return
            await self._forward_raw(scope, receive, tracking_send)
        except anyio.EndOfStream:
            label = label or "http"  # client left while sending its request
        finally:
            # The whole request's time (an audio answer's: until the client stopped reading,
            # or left), and when its start and first body bytes were sent and its client's
            # disconnect was seen (``proxy/timing.py``).
            status, elapsed, waited = timing.line()
            if native and self.apps is not None and 200 <= status < 300:
                # Navidrome's own API answers a refused token with 401: a success is a
                # signed-in caller.
                self.apps.native()
            # The byte range asked for (audio: a play's start, or a later range of it), and
            # whether the request named the file it holds (a condition on its entity tag).
            asked = header(list(scope["headers"]), b"range")
            if asked:
                shown = "".join(c for c in asked[:_LABEL_RANGE] if c.isprintable())
                named = [
                    name.decode()
                    for name in (b"if-range", b"if-none-match", b"if-match")
                    if header(list(scope["headers"]), name)
                ]
                waited += f", asked {shown}" + (f" ({', '.join(named)})" if named else "")
            access_log.info("%s %s %s %.0fms, %s", label, scope["method"], status, elapsed, waited)

    def _relocated(self, send: Send) -> Send:
        """``send`` with what Navidrome says of its own mount under the public one:
        Navidrome answers ``Location: <its BaseURL>/app/`` and sets its player cookie for
        ``Path=<its BaseURL>``, and the client is at ``<path_prefix>``
        (``prefix.relocated``, ``prefix.cookie_moved``). The same prefix on both sides:
        nothing to do."""
        public, own = self.prefix.encode(), self.navidrome_prefix.encode()
        if public == own:
            return send

        def said(key: bytes, value: bytes) -> bytes:
            name = key.lower()
            if name == b"location":
                return relocated(value, own, public)
            if name == b"set-cookie":
                return cookie_moved(value, own, public)
            return value

        async def sending(message: Any) -> None:
            if message["type"] == "http.response.start":
                headers = [(key, said(key, value)) for key, value in message.get("headers") or []]
                message = {**message, "headers": headers}
            await send(message)

        return sending

    async def _rest(self, scope: Scope, receive: Receive, send: Send) -> str:
        raw_path: bytes = scope.get("raw_path") or scope["path"].encode()
        name = raw_path[len(b"/rest/") :].decode("ascii", errors="replace").removesuffix(".view")
        method: str = scope["method"]
        headers: list[tuple[bytes, bytes]] = list(scope["headers"])
        query: bytes = scope.get("query_string", b"")
        asked = {k.lower() for k, _ in headers}
        if (
            method == "OPTIONS"
            and b"origin" in asked  # even an empty one
            and header(headers, b"access-control-request-method")
        ):
            # A CORS preflight: Navidrome answers it before it looks at the method or the
            # credentials. Nothing to check, nothing to do.
            await self._forward_raw(scope, receive, send)
            return f"rest {name} (preflight)"

        body: bytes | None = None
        streamed: AsyncIterator[bytes] | None = None
        # A request Navidrome answers with an error before it looks at any parameter - a
        # form longer, or with more parameters, than it reads; a query or a form its parser
        # refuses (a semicolon, a broken escape); a Content-Type its parser refuses - is
        # forwarded for that answer, with no handler: nothing in it is read here either,
        # and no work done for it.
        kind = body_kind(method, headers)
        refused = unreadable(query) or kind == "refused"
        if method not in ("GET", "HEAD"):
            # What Navidrome reads as parameters, Shijhon reads too - whatever its size: a
            # form, as far as Navidrome reads one. Another body holds no parameters: a
            # small one is read for the handlers (the JSON client profile of
            # getTranscodeDecision), a larger one streams through behind them.
            form = kind == "form"
            limit = BODY_LIMIT if form else min(self.max_parsed_body, BODY_LIMIT)
            data, ended = await read_body(receive, limit)
            refused = refused or (form and (len(data) > limit or not ended or unreadable(data)))
            if ended and len(data) <= limit and not refused:
                body = data
            else:
                streamed = _prepend(data, None if ended else stream_request_body(receive))

        async def built(query: bytes, body: bytes | None) -> RestCall:
            if body is not None and len(body) > _PARSED_INLINE:  # a long form: in a thread
                return await anyio.to_thread.run_sync(
                    RestCall.build, name, method, raw_path, query, headers, body
                )
            return RestCall.build(name, method, raw_path, query, headers, body)

        call = await built(b"" if refused else query, body)
        if not refused and call.form and len(call.params) > MAX_PARAMS:
            # Navidrome puts a form and the query together and reads them once more: more
            # parameters than it reads then, and it finds none of them.
            refused, streamed = True, _prepend(body or b"", None)
            call = await built(b"", None)
        if refused:
            call.query = query  # (forwarded as it came)
        label = f"rest {name}" + (f" c={call.client[:_LABEL_CLIENT]}" if call.client else "")
        handler = None if refused else self.handlers.get(name, self.fallback)
        ctx = RequestContext(self.checker, call, scope, music_gate=self.music_gate)
        try:
            try:
                early = None
                if self.before is not None and not refused:
                    early = await self.before(call, ctx)
                result: HandlerResult
                if early is not None and not ctx.bypass:
                    result = early
                else:
                    result = (
                        await handler(call, ctx) if handler is not None and not ctx.bypass else None
                    )
                # Some wrappers tolerate optional handler failures. An unavailable
                # current grant must still fail closed, including inside those wrappers.
                if ctx._gate_failed is not None:
                    raise ctx._gate_failed
                if ctx.bypass:
                    result = None  # forward the original call, never a rewritten one
                if (
                    isinstance(result, Forward | None)
                    and not refused
                    and not ctx.bypass
                    and ctx.refusal is None
                    and streamed is None
                ):
                    answered_call = result.call if isinstance(result, Forward) else call
                    selected = None
                    if self.final_library_answer is not None:
                        selected = await self.final_library_answer(answered_call, ctx)
                    elif self.upstream.library_answer is not None:
                        selected = await self.upstream.library_answer(answered_call)
                    if selected is not None:
                        from shijhon.views.answers import accepts_gzip

                        # Use the same framing as wrappers returning a selected GET;
                        # HEAD describes that representation and sends no body.
                        result = selected.reply(head=ctx.head, compress=accepts_gzip(answered_call))
                    if ctx._gate_failed is not None:
                        raise ctx._gate_failed
                    if ctx.bypass:
                        result = None
            finally:
                await ctx.close()
                if self.apps is not None and not refused and ctx.refusal is None:
                    self._seen(call, ctx)
        except CheckFailed as exc:
            # No verdict on the credentials, and a handler that cannot go on without one (a
            # placeholder's audio): an error, never a forward as if they were refused -
            # Navidrome would play the placeholder's silence.
            log.warning("credential check failed (%s): %s answered with an error", exc, name)
            await send_bytes(
                music_send(method, headers, send),
                502,
                b"Navidrome could not check the request's credentials\n",
                [(b"content-type", b"text/plain"), (b"retry-after", b"5")],
                head=ctx.head,
            )
            return label
        if ctx.refusal is not None:
            # Navidrome refused these credentials when Shijhon checked them: its answer,
            # not a second failure toward its login limit.
            await _send_refusal(ctx.refusal, send, head=ctx.head)
            return label
        if isinstance(result, Forward):
            call = result.call
        elif result is not None:
            await result(receive, music_send(method, headers, send))
            return label
        await self.forward_call(call, receive, send, streamed=streamed, reported=ctx.reported)
        return label

    def _seen(self, call: RestCall, ctx: RequestContext) -> None:
        """Connected apps learn of a request whose credentials Navidrome accepted: checked
        for it, or moments ago (the checker's cache). A request no one checked is not
        counted (a Subsonic answer of 200 can be a refusal)."""
        assert self.apps is not None
        if ctx._caller is None and (
            # (The cache is looked up for the browsing methods alone, which decide how an
            # app is described: covers and the like stay as quick as before.)
            not self.apps.browsing(call.name) or self.checker.known(call) is None
        ):
            return
        self.apps.rest(call.name, call.client, call.get("query"))

    async def forward_call(
        self,
        call: RestCall,
        receive: Receive,
        send: Send,
        *,
        streamed: AsyncIterator[bytes] | None = None,
        reported: Callable[[int, list[tuple[bytes, bytes]]], Report | None] | None = None,
    ) -> None:
        body: bytes | AsyncIterator[bytes] | None = streamed if streamed is not None else call.body
        headers = request_headers(call.headers, keep_length=streamed is not None)
        await self._send_upstream(
            call.http_method, call.raw_path, call.query, headers, body, receive, send,
            reported=reported,
        )  # fmt: skip

    async def _forward_raw(self, scope: Scope, receive: Receive, send: Send) -> None:
        method: str = scope["method"]
        headers = list(scope["headers"])
        has_body = method not in ("GET", "HEAD") and (
            header(headers, b"content-length") not in ("", "0")
            or header(headers, b"transfer-encoding") != ""
        )
        body = stream_request_body(receive) if has_body else None
        raw_path = scope.get("raw_path") or scope["path"].encode()
        await self._send_upstream(
            method,
            raw_path,
            scope.get("query_string", b""),
            request_headers(headers, keep_length=True),
            body,
            receive,
            send,
        )

    async def _send_upstream(
        self,
        method: str,
        raw_path: bytes,
        query: bytes,
        headers: list[tuple[bytes, bytes]],
        body: bytes | AsyncIterator[bytes] | None,
        receive: Receive,
        send: Send,
        *,
        reported: Callable[[int, list[tuple[bytes, bytes]]], Report | None] | None = None,
    ) -> None:
        try:
            response = await self.upstream.send(method, raw_path, query, headers, body)
        except httpx.HTTPError as exc:
            log.warning("navidrome unreachable: %s", type(exc).__name__)
            await send_bytes(
                music_send(method, headers, send) if raw_path.startswith(b"/rest/") else send,
                502,
                b"Navidrome is unreachable\n",
                [(b"content-type", b"text/plain")],
            )
            return
        if reported is None:
            await relay(response, receive, send, head=method == "HEAD")
            return
        answered = response_headers(response)
        try:
            report = reported(response.status_code, answered)
        except Exception as exc:  # (no report then: Navidrome's answer goes out all the same)
            log.warning("a forwarded answer's report failed: %s", type(exc).__name__)
            report = None
        await relay(response, receive, send, head=method == "HEAD", headers=answered, report=report)


def _native_operation(scope: Scope, raw_path: bytes) -> bool:
    """A signed read of Navidrome's own API (Connected apps): a GET or HEAD under
    ``/api/`` with a token (the header its clients send, or ``jwt``). Not a CORS
    preflight, which Navidrome answers 200 without any."""
    if not raw_path.startswith(b"/api/") or scope["method"] not in ("GET", "HEAD"):
        return False
    headers = list(scope["headers"])
    query: bytes = scope.get("query_string", b"")
    return bool(
        header(headers, b"x-nd-authorization")
        or header(headers, b"authorization")
        or query.startswith(b"jwt=")
        or b"&jwt=" in query
    )


async def _send_refusal(refusal: Refusal, send: Send, *, head: bool) -> None:
    """Navidrome's answer as it sent it: with a Content-Length only when it gave one (a
    long answer comes without)."""
    if any(k.lower() == b"content-length" for k, _ in refusal.headers):
        await send_bytes(send, refusal.status, refusal.body, refusal.headers, head=head)
        return
    start = {"type": "http.response.start", "status": refusal.status, "headers": refusal.headers}
    try:
        await send(start)
        await send({"type": "http.response.body", "body": b"" if head else refusal.body})
    except OSError:
        log.debug("client disconnected")


async def _prepend(first: bytes, rest: AsyncIterator[bytes] | None) -> AsyncIterator[bytes]:
    yield first
    if rest is not None:
        async for chunk in rest:
            yield chunk

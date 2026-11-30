"""Shijhon under a path of its public address (``[server] path_prefix``).

A reverse proxy passes requests on with the prefix, as it does for a Navidrome with a
``BaseURL``. The prefix is taken off once, where a request comes in: behind that point
Shijhon routes, matches raw paths and refuses dot segments on the same paths as at the
root. A request that is not under the prefix is answered here and goes nowhere: neither
to a handler nor to Navidrome.

The prefix holds unreserved characters only (``config.PATH_PREFIX``), so it has one
spelling: a request is under it when its decoded path and its raw path both begin with
those very characters. A path that spells the prefix with percent-escapes is not under
it. The prefix comes from the configuration alone, never from a request header.

The applications mounted inside Shijhon (the dashboard, agent access) are frameworks'
routers, which build addresses themselves: a redirect to a path with its slash, for one.
They get the request as it came, with the prefix as its ASGI ``root_path``
(``mounted``): they route on what follows it, and what they build is under it.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from urllib.parse import unquote_to_bytes

from shijhon.proxy.upstream import Scope, Send, send_bytes

# In a scope whose prefix was taken off: (the prefix, the path and the raw path as they came).
PUBLIC = "shijhon.public"


def under_prefix(prefix: str, scope: Scope) -> Scope | None:
    """A copy of the request's scope with the prefix taken off its path and raw path; None
    for a request that is not under the prefix."""
    path: str = scope["path"]
    raw: bytes = scope.get("raw_path") or path.encode()
    marker = prefix.encode()
    public = (prefix, path, raw)
    if path == prefix and raw == marker:
        return {**scope, "path": "/", "raw_path": b"/", PUBLIC: public}
    if path.startswith(prefix + "/") and raw.startswith(marker + b"/"):
        inner = {"path": path[len(prefix) :], "raw_path": raw[len(marker) :]}
        return {**scope, **inner, PUBLIC: public}
    return None


def mounted(scope: Scope, from_proxy: Callable[[str], bool] | None = None) -> Scope:
    """The scope a mounted application gets: the request's path as it came, and the
    prefix as its ``root_path`` (ASGI's way to say where an application is mounted); and,
    behind a TLS proxy among ``[server] trusted_proxies`` (``from_proxy``, by the peer's
    address) that says ``X-Forwarded-Proto: https``, the scheme ``https`` - so that an
    address the framework builds itself (a redirect to a path with its slash) is the one
    the browser reached. A direct connection's header changes nothing. A request that
    came without a prefix keeps its path."""
    peer = str((scope.get("client") or ("",))[0])
    trusted = from_proxy is not None and from_proxy(peer)
    if trusted and scope.get("type") == "http" and scope.get("scheme") == "http":
        said = dict(scope.get("headers") or []).get(b"x-forwarded-proto", b"")
        if said.split(b",")[0].strip().lower() == b"https":
            scope = {**scope, "scheme": "https"}
    public = scope.get(PUBLIC)
    if public is None:
        return scope
    prefix, path, raw = public
    return {**scope, "path": path, "raw_path": raw, "root_path": prefix}


async def outside_prefix(prefix: str, scope: Scope, send: Send) -> None:
    """The answer to a request that is not under the prefix."""
    if scope["type"] == "websocket":
        await send({"type": "websocket.close", "code": 1003})
        return
    await send_bytes(
        send,
        404,
        f"Not found: Shijhon is under {prefix}/ at this address\n".encode(),
        [(b"content-type", b"text/plain"), (b"cache-control", b"no-store")],
        head=str(scope["method"]).upper() == "HEAD",
    )


# What a path may not hold to be moved from one mount to another, or to be a page to
# return to: an escaped slash, backslash or dot (a second spelling of a separator or of
# a dot segment), a backslash, a control character or a space.
_UNSAFE = re.compile(rb"%2[fFeE]|%5[cC]|[\\\x00-\x20\x7f]")


def plain_path(path: bytes) -> bool:
    """Whether a path (no query, no fragment) leads where it says: it begins with one
    slash, has no empty part before its end and no dot segment, in any spelling. A
    browser resolves such a path to itself."""
    if not path.startswith(b"/") or _UNSAFE.search(path):
        return False
    parts = path.split(b"/")[1:]
    if any(part == b"" for part in parts[:-1]):
        return False
    return all(unquote_to_bytes(part) not in (b".", b"..") for part in parts)


def _split(value: bytes) -> tuple[bytes, bytes]:
    """(The path, the query and fragment with their marks) of a path reference."""
    cut = min(at for at in (value.find(b"?"), value.find(b"#"), len(value)) if at >= 0)
    return value[:cut], value[cut:]


def _moved(path: bytes, own: bytes, public: bytes) -> bytes | None:
    """A path under Navidrome's mount ``own`` as the same path under the public mount;
    None for a path that is not under ``own``, or that is not plain past it (the result
    would not be sure to stay under the public mount)."""
    if path != own and not path.startswith(own + b"/"):
        return None
    tail = path[len(own) :]
    if tail and not plain_path(tail):
        return None
    return public + tail or b"/"


def relocated(value: bytes, own: bytes, public: bytes) -> bytes:
    """A ``Location`` of Navidrome's for the client: a path under Navidrome's own mount
    (``own``, its BaseURL) leads under the public one (``public``), its query and
    fragment kept. A local path that cannot be moved - one outside Navidrome's mount, or
    with dot segments, empty parts or escaped separators, which a browser could resolve
    to another place - leads to the public mount itself. This translates Navidrome's
    local redirects: a local path it sends is always a plain path under the public mount.
    An address that is not a local path (absolute, a network-path reference, relative)
    is Navidrome's own and passed on as it came, as are all of them when both mounts are
    the same."""
    if own == public or not value.startswith(b"/") or value.startswith(b"//"):
        return value
    path, rest = _split(value)
    moved = _moved(path, own, public)
    return (public or b"/") if moved is None else moved + rest


def cookie_moved(value: bytes, own: bytes, public: bytes) -> bytes:
    """A ``Set-Cookie`` of Navidrome's (its player cookie) for the client: a ``Path``
    under Navidrome's own mount becomes the same path under the public one, so that the
    browser sends the cookie back to the public music path and not to its neighbors.
    Every other attribute, and a path that is not under Navidrome's mount, stay."""
    if own == public:
        return value
    parts = value.split(b";")
    for at, part in enumerate(parts):
        name, mark, path = part.partition(b"=")
        if at == 0 or not mark or name.strip().lower() != b"path":  # (0: the cookie itself)
            continue
        moved = _moved(path.strip().rstrip(b"/") or (b"" if own else b"/"), own, public)
        if own == b"" and path.strip() == b"/":
            moved = public or b"/"
        if moved is not None:
            parts[at] = name + b"=" + moved
    return b";".join(parts)

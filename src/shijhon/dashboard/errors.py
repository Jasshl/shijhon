"""Recent errors for Diagnostics: Shijhon's own warnings and errors of the last day, the
same message counted once with its last time. Messages are redacted like the log."""

from __future__ import annotations

import ast
import functools
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from shijhon.log import clean

KEEP_SECONDS = 86400.0
MAX_KINDS = 200

# Where a message came from, by logger name (the rest: the module's name).
_WHERE = {
    "shijhon.delivery": "Playback",
    "shijhon.catalog": "Catalog",
    "shijhon.views": "Views",
    "shijhon.fill": "Albums",
    "shijhon.matching": "Albums",
    "shijhon.placeholders": "Placeholders",
    "shijhon.navidrome": "Navidrome",
    "shijhon.proxy": "Proxy",
    "shijhon.dashboard": "Dashboard",
}


@dataclass
class Recent:
    where: str
    message: str  # as logged, redacted (the private page)
    last: float
    times: int
    # Where it was logged, for ``kind``: (file, line, format string, with arguments, level).
    site: tuple[str, int, object, bool, str] = ("", 0, "", False, "WARNING")

    @functools.cached_property
    def kind(self) -> str:
        """The code's wording, what it named left out (the copied report). Worked out when
        a report is made - its source is read then, not where the warning was logged."""
        return kind_of(*self.site)


# A printf placeholder of a logging call (``%s``, ``%d``, ``%.0f``, ``%(name)s``).
_PLACEHOLDER = re.compile(r"%(?:\([^)]*\))?[-#0 +]*(?:\*|\d+)?(?:\.(?:\*|\d+))?[a-zA-Z%]")


_PACKAGE = Path(__file__).resolve().parents[1]  # Shijhon's source
_LEVELS = frozenset({"debug", "info", "warning", "warn", "error", "exception", "critical"})


@functools.lru_cache(maxsize=512)
def _wordings(path: str) -> dict[int, frozenset[str]]:
    """In one of Shijhon's source files: for each line, the literal wordings of the logging
    calls that span it (``x.warning("...", ...)``, ``x.log(level, "...")``)."""
    found: dict[int, set[str]] = {}
    try:
        tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError):
        return {}
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        name = node.func.attr
        first = (
            node.args[0] if name in _LEVELS and node.args
            else node.args[1] if name == "log" and len(node.args) > 1
            else None
        )  # fmt: skip
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            for line in range(node.lineno, (node.end_lineno or node.lineno) + 1):
                found.setdefault(line, set()).add(first.value)
    return {line: frozenset(words) for line, words in found.items()}


def _registered(pathname: str, lineno: int, msg: object) -> bool:
    if not isinstance(msg, str):
        return False
    try:
        path = Path(pathname).resolve()
    except (OSError, ValueError):
        return False
    if _PACKAGE not in path.parents:
        return False
    return msg in _wordings(str(path)).get(lineno, frozenset())


def registered(record: logging.LogRecord) -> bool:
    """Whether a record's wording is a literal written at its logging call in Shijhon's own
    source - never text made at runtime, which may hold what it names."""
    return _registered(record.pathname, record.lineno, record.msg)


# A level in the fallback's words.
_LEVEL_WORDS = {"WARNING": "a warning", "ERROR": "an error", "CRITICAL": "a critical error"}


def kind_of(pathname: str, lineno: int, msg: object, has_args: bool, level: str) -> str:
    """What a record says without what it names, for the copied report: the wording written
    at its call in Shijhon's source (``registered``), each placeholder as "…" - else only
    that there was a warning or an error. One line, at most 200 characters."""
    words = _LEVEL_WORDS.get(level, "a warning")
    if not _registered(pathname, lineno, msg):
        return f"{words}, its wording kept on the Diagnostics page"
    template = str(msg)
    if not has_args:
        return clean(template.replace("%%", "%"))[:200] or words
    found = _PLACEHOLDER.sub(lambda m: "%" if m.group(0) == "%%" else "…", template)
    return clean(found)[:200] or words


def kind(record: logging.LogRecord) -> str:
    """``kind_of`` a record."""
    return kind_of(*_site(record))


def _site(record: logging.LogRecord) -> tuple[str, int, object, bool, str]:
    return (record.pathname, record.lineno, record.msg, bool(record.args), record.levelname)


def where(name: str) -> str:
    for prefix, label in _WHERE.items():
        if name == prefix or name.startswith(prefix + "."):
            return label
    return name.removeprefix("shijhon.") or "Shijhon"


class RecentErrors(logging.Handler):
    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        super().__init__(logging.WARNING)
        self.clock = clock
        self._seen: dict[tuple[str, str], Recent] = {}

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = clean(record.getMessage())  # one line, redacted, as in the log
        except Exception:  # a malformed record must not break logging
            return
        message = message[:300] if message else record.levelname.lower()
        key = (where(record.name), message)
        now = self.clock()
        seen = self._seen.get(key)
        if seen is None:
            self._seen[key] = Recent(key[0], message, now, 1, _site(record))
        else:
            seen.last, seen.times = now, seen.times + 1
        if len(self._seen) > MAX_KINDS:
            self._prune(now, keep=MAX_KINDS // 2)

    def _prune(self, now: float, keep: int | None = None) -> None:
        items = sorted(self._seen.items(), key=lambda item: item[1].last, reverse=True)
        items = [item for item in items if now - item[1].last < KEEP_SECONDS]
        self._seen = dict(items[:keep] if keep is not None else items)

    def recent(self, limit: int = 50) -> list[Recent]:
        self._prune(self.clock())
        return sorted(self._seen.values(), key=lambda r: r.last, reverse=True)[:limit]

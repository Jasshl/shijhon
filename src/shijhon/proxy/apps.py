"""The apps that connect, from the requests they make (Diagnostics' "Connected apps").

Each app is named by its own ``c`` parameter, as it reports it (devices running the same
app share it); no app is named here. Only requests whose credentials Navidrome accepted
count (``ProxyApp._seen``). Per app, for about the last day: when it was last seen, which
API style it browses with, whether it used a view whose answers can carry the catalog's
results (what it can show, not what it showed), and whether it searches the server, copies
the library (searches with an empty query), or most likely searches a copy it keeps. It
only informs: no answer depends on it. Memory is bounded (``MOST_APPS`` apps, an hour's
counts each for the window), nothing is written to disk, and a request costs a few
dictionary operations.

Which Subsonic methods belong to which style, and whose answers can carry the catalog's
results, is decided here alone (``ID3``, ``FOLDERS``, ``CATALOG_METHODS``).
"""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass

# Browsing by artist and album (ID3 tags).
ID3 = frozenset(
    {
        "getartists",
        "getartist",
        "getalbum",
        "getalbumlist2",
        "getstarred2",
        "search3",
        "getsong",
        "gettopsongs",
        "getsimilarsongs2",
        "getartistinfo2",
        "getalbuminfo2",
    }
)
# Browsing by folder.
FOLDERS = frozenset(
    {
        "getindexes",
        "getmusicdirectory",
        "getalbumlist",
        "getstarred",
        "search2",
        "search",
        "getsimilarsongs",
        "getartistinfo",
        "getalbuminfo",
    }
)
SEARCHES = frozenset({"search", "search2", "search3"})
# The methods whose answers can carry the catalog's results (a search only with a text: an
# empty query copies the library): the ID3 ones and their folder twins (``getIndexes``
# lists the library's artists only, as ``getArtists``).
CATALOG_METHODS = frozenset(
    {
        "search3",
        "getartist",
        "getalbum",
        "getalbumlist2",
        "gettopsongs",
        "getsimilarsongs2",
        "getartistinfo2",
        "search2",
        "getmusicdirectory",
        "getalbumlist",
        "getsimilarsongs",
        "getartistinfo",
    }
)

WINDOW_SECONDS = 24 * 3600  # what "recent" covers (about: the oldest hour goes whole)
BUCKET_SECONDS = 3600
MOST_APPS = 32  # the apps kept, the most recently seen
NAME_CHARS = 64
# Browsing calls in the window without a single search before an app is taken to search a
# copy on the device.
SYNC_CALLS = 50
MOSTLY = 0.8  # the share of browsing calls that makes a style the app's own

# The counts of one hour: ID3 calls, folder calls (searches among them), searches of the
# server with a text, searches with an empty query (copies), calls whose answers can carry
# the catalog's results, other calls.
_ID3, _FOLDERS, _SEARCHES, _COPIES, _CATALOG, _OTHER = range(6)
_SLOTS = 6


class _Seen:
    __slots__ = ("hours", "last")

    def __init__(self) -> None:
        self.last = 0.0
        self.hours: dict[int, list[int]] = {}

    def count(self, now: float, slot: int, *also: int) -> None:
        self.last = now
        hour = int(now // BUCKET_SECONDS)
        counts = self.hours.get(hour)
        if counts is None:
            counts = self.hours[hour] = [0] * _SLOTS
            oldest = hour - WINDOW_SECONDS // BUCKET_SECONDS
            for old in [h for h in self.hours if h <= oldest]:
                del self.hours[old]
        counts[slot] += 1
        for more in also:
            counts[more] += 1

    def totals(self, now: float) -> list[int]:
        oldest = int(now // BUCKET_SECONDS) - WINDOW_SECONDS // BUCKET_SECONDS
        found = [0] * _SLOTS
        for hour, counts in self.hours.items():
            if hour > oldest:
                for slot in range(_SLOTS):
                    found[slot] += counts[slot]
        return found


@dataclass(frozen=True)
class App:
    """One app as Diagnostics shows it."""

    name: str  # its own ``c``; "" for Navidrome's own API, which carries none
    last: float  # wall clock
    requests: int  # in the window
    style: str  # "id3", "folders", "both", "native", or "playback" (no browsing seen)
    catalog: str  # "can" (it used a view that can carry them), "cannot", or "unknown"
    search: str  # "server", "copies" (empty queries), "device" (a guess) or "unknown"


class ConnectedApps:
    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self._apps: OrderedDict[str, _Seen] = OrderedDict()
        self._native = _Seen()

    def rest(self, method: str, client: str, query: str | None) -> None:
        """A Subsonic request: its method, the app's ``c`` and a search's query."""
        if not client:
            return
        name = client[:NAME_CHARS]
        seen = self._apps.get(name)
        if seen is None and not name.isprintable():
            name = "".join(c for c in name if c.isprintable())
            seen = self._apps.get(name)
        if seen is None:
            if not name:
                return
            seen = self._apps[name] = _Seen()
            if len(self._apps) > MOST_APPS:
                self._apps.popitem(last=False)
        else:
            self._apps.move_to_end(name)
        method = method.lower()
        slot = _ID3 if method in ID3 else _FOLDERS if method in FOLDERS else _OTHER
        also: list[int] = []
        text = bool(query and query.strip('" '))
        if method in SEARCHES:
            # (An empty query is how many apps copy the whole library: no search.)
            also.append(_SEARCHES if text else _COPIES)
        if method in CATALOG_METHODS and (text or method not in SEARCHES):
            also.append(_CATALOG)
        seen.count(self.clock(), slot, *also)

    @staticmethod
    def browsing(method: str) -> bool:
        """Whether a method tells how an app browses (``ID3``, ``FOLDERS``)."""
        method = method.lower()
        return method in ID3 or method in FOLDERS

    def native(self) -> None:
        """A request to Navidrome's own API (its website, apps set up as a Navidrome)."""
        self._native.count(self.clock(), _OTHER)

    def seen(self) -> list[App]:
        """The apps seen in the window, the most recent first."""
        now = self.clock()
        found = []
        for name, seen in self._apps.items():
            counts = seen.totals(now)
            if not counts[_ID3] + counts[_FOLDERS] + counts[_OTHER]:
                continue
            found.append(_described(name, seen.last, counts))
        requests = sum(self._native.totals(now))
        if requests:
            found.append(App("", self._native.last, requests, "native", "cannot", "unknown"))
        return sorted(found, key=lambda app: app.last, reverse=True)


def _described(name: str, last: float, counts: list[int]) -> App:
    id3, folders = counts[_ID3], counts[_FOLDERS]
    browsing = id3 + folders  # (searches among them)
    if not browsing:
        style = "playback"
    elif id3 >= MOSTLY * browsing:
        style = "id3"
    elif folders >= MOSTLY * browsing:
        style = "folders"
    else:
        style = "both"
    catalog = "can" if counts[_CATALOG] else "cannot" if browsing else "unknown"
    if counts[_SEARCHES]:
        search = "server"
    elif counts[_COPIES]:
        search = "copies"
    elif browsing >= SYNC_CALLS:  # (browsing a lot, searching never)
        search = "device"
    else:
        search = "unknown"
    return App(name, last, browsing + counts[_OTHER], style, catalog, search)

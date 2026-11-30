"""Connected apps (``proxy/apps.py``): each app by its own ``c``, its API style, whether it
used a view that can carry the catalog's results, how it searches (a guess where it is one),
a recent window, bounded memory, and a request path that stays cheap."""

from __future__ import annotations

import time

from shijhon.proxy import apps
from shijhon.proxy.apps import CATALOG_METHODS, FOLDERS, ID3, MOST_APPS, SYNC_CALLS, ConnectedApps


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


def test_an_app_by_its_own_name_and_style() -> None:
    clock = Clock()
    seen = ConnectedApps(clock)
    for method in ("ping", "getArtists", "getArtist", "getAlbum", "stream", "getCoverArt"):
        seen.rest(method, "Some Player", None)
    seen.rest("search3", "Some Player", "night")
    clock.now += 5
    for method in ("getIndexes", "getMusicDirectory", "getMusicDirectory", "search2"):
        seen.rest(method, "Folder App", "x" if method.startswith("search") else None)
    found = seen.seen()
    assert [a.name for a in found] == ["Folder App", "Some Player"]  # the most recent first
    folder, player = found
    assert (player.style, player.catalog, player.search) == ("id3", "can", "server")
    assert player.requests == 7 and player.last == clock.now - 5
    # (The folder methods carry the catalog's results as the ID3 ones do.)
    assert (folder.style, folder.catalog, folder.search) == ("folders", "can", "server")


def test_copying_the_library_is_neither_a_search_nor_a_catalog_view() -> None:
    """Review should-fix 6: fifty empty-query ``search3`` requests copy the library: no
    catalog view was used, and no search of the server."""
    seen = ConnectedApps(Clock())
    for _ in range(25):
        seen.rest("search3", "Syncer", "")
        seen.rest("search3", "Syncer", '""')
    (syncer,) = seen.seen()
    assert (syncer.style, syncer.catalog, syncer.search) == ("id3", "cannot", "copies")


def test_browsing_a_lot_without_searching_is_a_guess() -> None:
    seen = ConnectedApps(Clock())
    for _ in range(SYNC_CALLS):
        seen.rest("getArtists", "Browser", None)
    for _ in range(3):
        seen.rest("getArtists", "Few", None)
    by_name = {a.name: a for a in seen.seen()}
    assert (by_name["Browser"].search, by_name["Browser"].catalog) == ("device", "cannot")
    assert by_name["Few"].search == "unknown"  # (too few requests to tell)
    seen.rest("getArtist", "Browser", None)  # an artist page: a view that can carry them
    assert {a.name: a for a in seen.seen()}["Browser"].catalog == "can"


def test_playback_alone_and_both_styles() -> None:
    seen = ConnectedApps(Clock())
    for method in ("stream", "scrobble", "getCoverArt"):
        seen.rest(method, "Streamer", None)
    for method in ("getAlbum", "getMusicDirectory"):
        seen.rest(method, "Mixed", None)
    by_name = {a.name: a for a in seen.seen()}
    assert (by_name["Streamer"].style, by_name["Streamer"].catalog) == ("playback", "unknown")
    assert (by_name["Mixed"].style, by_name["Mixed"].catalog) == ("both", "can")


def test_navidromes_own_api_has_no_app_name_and_no_catalog() -> None:
    seen = ConnectedApps(Clock())
    seen.native()
    seen.native()
    (native,) = seen.seen()
    assert (native.name, native.style, native.catalog, native.requests) == (
        "",
        "native",
        "cannot",
        2,
    )


def test_which_methods_can_carry_the_catalog_is_decided_in_one_place(monkeypatch) -> None:
    """The folder twins of the ID3 methods that carry catalog results carry them too;
    ``getIndexes`` does not (as ``getArtists``). A method that joins ``CATALOG_METHODS``
    changes nothing else."""
    assert not ID3 & FOLDERS
    assert {
        "search2", "getmusicdirectory", "getalbumlist", "getsimilarsongs", "getartistinfo"
    } == FOLDERS & CATALOG_METHODS  # fmt: skip
    folder = ConnectedApps(Clock())
    folder.rest("getMusicDirectory", "Folder Browser", None)
    assert folder.seen()[0].catalog == "can"
    seen = ConnectedApps(Clock())
    seen.rest("getIndexes", "Folder App", None)
    assert seen.seen()[0].catalog == "cannot"
    monkeypatch.setattr(apps, "CATALOG_METHODS", CATALOG_METHODS | {"getindexes"})
    seen.rest("getIndexes", "Folder App", None)
    assert seen.seen()[0].catalog == "can"


def test_the_window_and_memory_are_bounded() -> None:
    clock = Clock()
    seen = ConnectedApps(clock)
    seen.rest("getAlbum", "Old", None)
    clock.now += apps.WINDOW_SECONDS + apps.BUCKET_SECONDS
    seen.rest("getAlbum", "New", None)
    assert [a.name for a in seen.seen()] == ["New"]
    for number in range(MOST_APPS * 3):
        seen.rest("ping", f"App {number}", None)
    assert len(seen._apps) == MOST_APPS
    assert "New" not in {a.name for a in seen.seen()}  # (the least recently seen went)
    for _ in range(100):  # one app's hours are kept for the window alone
        clock.now += apps.BUCKET_SECONDS
        seen.rest("ping", "Steady", None)
    assert len(seen._apps["Steady"].hours) <= apps.WINDOW_SECONDS // apps.BUCKET_SECONDS + 1


def test_names_are_shortened_and_printable() -> None:
    seen = ConnectedApps(Clock())
    seen.rest("ping", "A" * 500, None)
    seen.rest("ping", "Bad\nName\x1b[31m", None)
    seen.rest("ping", "\n\t", None)  # (nothing left: not kept)
    seen.rest("ping", "", None)  # (no name)
    names = {a.name for a in seen.seen()}
    assert names == {"A" * apps.NAME_CHARS, "BadName[31m"}


def test_a_request_costs_microseconds() -> None:
    """The request path stays as fast: one request's bookkeeping, measured."""
    seen = ConnectedApps()
    names = [f"App {n}" for n in range(8)]
    rounds = 20_000
    started = time.perf_counter()
    for number in range(rounds):
        seen.rest("getAlbumList2", names[number % 8], None)
    each = (time.perf_counter() - started) / rounds
    assert each < 50e-6, f"{each * 1e6:.1f} µs a request"

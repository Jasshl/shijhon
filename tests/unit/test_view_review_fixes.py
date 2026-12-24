"""Focused regressions for request authentication, capture and artist fallbacks."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import pytest

from shijhon.access import AccessDenied
from shijhon.catalog.model import CatalogArtist, CatalogRef
from shijhon.collection.visibility import Visibility
from shijhon.proxy.auth import Caller
from shijhon.proxy.params import RestCall
from shijhon.views.additions import CatalogAdditions
from shijhon.views.answers import LibraryAnswer, library_answer
from shijhon.views.commits import REFUSED_DOWNLOAD, Commits
from shijhon.views.complete import CompleteAlbums
from shijhon.views.ids import CatalogId

pytestmark = pytest.mark.anyio


def call(method: str, pairs: list[tuple[str, str]]) -> RestCall:
    return RestCall.build(
        method, "POST", ("/rest/" + method).encode(), urlencode(pairs).encode(), [], None
    )


async def test_album_action_authenticates_before_any_pending_lookup() -> None:
    commits = object.__new__(Commits)
    commits.owned = SimpleNamespace(pending=AsyncMock(return_value=True), fill_album=AsyncMock())
    asked = call("star", [("albumId", str(n)) for n in range(10_000)])
    ctx = SimpleNamespace(caller=AsyncMock(return_value=None), kept={})
    await commits._album_action("star", asked, ctx)
    commits.owned.pending.assert_not_awaited()
    commits.owned.fill_album.assert_not_awaited()
    ctx.caller.return_value = Caller("listener")
    await commits._album_action("star", call("star", [("albumId", "one")]), ctx)
    commits.owned.fill_album.assert_awaited_once_with("one", "star")


@pytest.mark.parametrize("completion", [False, True])
async def test_only_completion_capture_needs_a_late_credential_proof(completion: bool) -> None:
    caller = Caller("listener")
    checker = SimpleNamespace(check=AsyncMock(return_value=caller))
    access = SimpleNamespace(grants=AsyncMock(side_effect=AccessDenied))
    upstream = SimpleNamespace(library_answer=None)
    visibility = Visibility(upstream, checker, access, None, None)
    upstream.library_answer = visibility.answer
    asked = call("search3", [("query", "Orchard")])
    if completion:
        answer = await library_answer(upstream, asked, caller=caller)
        checker.check.assert_awaited_once_with(asked, fresh=True)
    else:
        answer = await visibility.final_answer(
            asked, SimpleNamespace(caller=AsyncMock(return_value=caller))
        )
        checker.check.assert_not_awaited()
    assert answer is not None
    access.grants.assert_awaited_once_with("listener")


async def test_artist_capture_passes_the_verified_caller() -> None:
    caller = Caller("listener")
    failed = LibraryAnswer(200, [], b'{"subsonic-response":{"status":"failed"}}')
    upstream = SimpleNamespace(library_answer=AsyncMock(return_value=failed))
    additions = CatalogAdditions(SimpleNamespace(), None, upstream)
    asked = call("getArtist", [("id", "native")])
    assert await additions.artist_page(
        asked, SimpleNamespace(caller=AsyncMock(return_value=caller))
    )
    upstream.library_answer.assert_awaited_once_with(asked, caller=caller)


@pytest.mark.parametrize("detail", [False, True])
async def test_complete_capture_passes_the_verified_caller(detail: bool) -> None:
    caller = Caller("listener")
    failed = LibraryAnswer(200, [], b'{"subsonic-response":{"status":"failed"}}')
    upstream = SimpleNamespace(library_answer=AsyncMock(return_value=failed))
    fills = SimpleNamespace(
        viewable=AsyncMock(return_value=True),
        view=AsyncMock(return_value=(None, "unavailable")),
        any_shown=AsyncMock(return_value=True),
        any_shown_known=lambda: None,
    )
    complete = CompleteAlbums(fills, upstream)
    asked = call("getAlbum" if detail else "getAlbumList2", [("id", "native")])
    ctx = SimpleNamespace(caller=AsyncMock(return_value=caller), head=False, refusal=None)
    result = (
        await complete._view(asked, ctx)
        if detail
        else await complete.wrap_list("getAlbumList2", None)(asked, ctx)
    )
    assert result is not None
    upstream.library_answer.assert_awaited_once_with(asked, caller=caller)


async def test_both_service_artist_searches_are_scoped_to_the_configured_library() -> None:
    artist = CatalogArtist(CatalogRef("demo", "artist"), "Glass Orchard")
    native = SimpleNamespace(
        library_id=7,
        subsonic=AsyncMock(
            return_value={"searchResult3": {"artist": [{"id": "native", "name": artist.name}]}}
        ),
    )
    additions = CatalogAdditions(None, None, None, navidrome=native, library_id=7)
    assert await additions._library_artist_checked(artist.name) == ("native", True)
    assert ("musicFolderId", "7") in native.subsonic.await_args.args[1]
    commits = object.__new__(Commits)
    commits.navidrome, commits._fetch = native, AsyncMock(return_value=artist)
    assert await commits._artist(CatalogId("ar", artist.ref)) == "native"
    assert ("musicFolderId", "7") in native.subsonic.await_args.args[1]


async def test_refused_native_artist_mapping_falls_back_to_the_virtual_page() -> None:
    catalog = SimpleNamespace(key="demo")
    additions = CatalogAdditions(catalog, None, None, navidrome=SimpleNamespace())
    additions._within_budget = AsyncMock(
        return_value=(CatalogArtist(CatalogRef("demo", "artist"), "Glass Orchard"), "ok")
    )
    additions._library_artist = AsyncMock(return_value="native")
    additions._navidrome = AsyncMock(
        return_value=LibraryAnswer(
            200, [], b'{"subsonic-response":{"status":"failed","error":{"code":70}}}'
        )
    )
    asked = call("getArtist", [("id", "sh.ar.demo.artist")])
    assert (
        await additions.catalog_artist_page(
            asked, SimpleNamespace(caller=AsyncMock(return_value=Caller("listener")))
        )
        is None
    )


async def test_download_refusal_names_only_the_refused_targets() -> None:
    assert "album or artist" in REFUSED_DOWNLOAD
    assert "playlist" not in REFUSED_DOWNLOAD


@pytest.mark.anyio
async def test_every_favorited_artist_is_added_with_navidrome_s_entry() -> None:
    """The artists index adds the favorited artists it lacks, however many, from
    Navidrome's entries of them, in their groups and name order, asking Navidrome nothing
    more (its favorites of songs and albums cannot crowd them out); one listed already
    is not added again, and one without a name is left out."""
    import json

    from shijhon.collection.query_index import SourcePage

    entries = [(f"fav{n:03d}", json.dumps({"name": f"Fan {n:03d}"})) for n in range(250)]
    visibility = Visibility(SimpleNamespace(), None, None, None, None)
    page = SourcePage(
        [
            {"id": "ar1", "name": "Ash", "__index": "A"},
            {"id": "ar2", "name": "Zed", "__index": "Z"},
        ],
        2,
    )
    favorites = [*entries, ("ar1", json.dumps({"name": "Ash"})), ("nameless", "{}")]
    added = await visibility._favorites(page, favorites)
    assert [r["id"] for r in added.rows] == ["ar1", *(i for i, _ in entries), "ar2"]
    assert added.total == 252 and {r["__index"] for r in added.rows[1:-1]} == {"F"}
    assert all(r.get("__favorite") for r in added.rows[1:-1])
    assert added.rows[1]["coverArt"] == "ar-fav000" and added.rows[1]["albumCount"] == 0


def test_a_large_artists_index_is_merged_in_one_pass() -> None:
    """20,000 native rows and 5,000 favorited artists they lack: in order, quickly."""
    import string
    import time

    from shijhon.collection.visibility import merge_artists

    letters = string.ascii_uppercase
    rows = [
        {"id": f"n{n}", "name": f"{letters[n * 26 // 20000]} {n:05d}",
         "__index": letters[n * 26 // 20000]}
        for n in range(20000)
    ]  # fmt: skip
    extra = [{"id": f"f{n}", "name": f"{letters[n % 26]} {n:05d}x"} for n in range(5000)]
    extra.append({"id": "digits", "name": "50 Voices"})
    started = time.perf_counter()
    merged = merge_artists(rows, extra, ["The"])
    took = time.perf_counter() - started
    assert len(merged) == 25001 and merged[-1]["id"] == "digits"
    assert merged[-1]["__index"] == "#"
    keys = [(r["__index"], r["name"].casefold()) for r in merged[:-1]]
    assert keys == sorted(keys)
    assert took < 0.5, f"the merge took {took:.2f} s"

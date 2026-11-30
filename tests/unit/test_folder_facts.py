"""What folder answers read of library albums (``CatalogAdditions._described``) and how a
same-name artist of an artist's folder is resolved (``_discography``): known facts are
kept, a slow answer is waited for only so long, and the saved discography, which every
account shares, never depends on one account's selection."""

from __future__ import annotations

from typing import Any

import anyio
import pytest

from shijhon.catalog.base import PartialReleases, SearchResults
from shijhon.catalog.model import CatalogArtist, CatalogRef, CatalogRelease, ReleaseKind
from shijhon.views.additions import CatalogAdditions

pytestmark = pytest.mark.anyio


def views() -> CatalogAdditions:
    return CatalogAdditions(None, None, None)  # type: ignore[arg-type]


def album(ident: str, name: str = "Album") -> dict[str, Any]:
    return {"id": ident, "name": name, "isDir": True}


def facts(answer: dict[str, dict[str, Any]] | None, delay: float = 0.0) -> Any:
    asked: list[int] = []

    async def read() -> dict[str, dict[str, Any]] | None:
        asked.append(1)
        if delay:
            await anyio.sleep(delay)
        return answer

    read.asked = asked  # type: ignore[attr-defined]
    return read


async def test_a_search_s_window_keeps_what_was_known_of_an_album_it_leaves_out() -> None:
    v = views()
    page = facts({"a": {"id": "a", "releaseTypes": ["single"]}})
    described = await v._described([album("a")], page, whole=True)
    assert described[0]["releaseTypes"] == ["single"]
    # A search whose first rows tell of "b" only: "a" keeps its type.
    window = facts({"b": {"id": "b", "releaseTypes": ["album"]}})
    described = await v._described([album("a"), album("b")], window, whole=False)
    assert [d.get("releaseTypes") for d in described] == [["single"], ["album"]]
    # ... and it is still known for the artist's folder afterward: nothing is asked.
    again = facts(None)
    described = await v._described([album("a"), album("b")], again, whole=True)
    assert [d.get("releaseTypes") for d in described] == [["single"], ["album"]]
    assert again.asked == []


async def test_an_album_a_search_leaves_out_is_not_known_but_one_a_page_leaves_out_is() -> None:
    v = views()
    window = facts({})
    await v._described([album("c")], window, whole=False)
    assert not v._facts_known([album("c")])  # asked again next time
    page = facts({})
    await v._described([album("c")], page, whole=True)
    assert v._facts_known([album("c")])  # the artist's page has no facts of it


async def test_a_slow_answer_is_waited_for_only_so_long_and_nothing_is_kept() -> None:
    v = views()
    await v._described([album("a")], facts({"a": {"releaseTypes": ["single"]}}), whole=True)
    slow = facts({"a": {"releaseTypes": ["ep"]}, "d": {"releaseTypes": ["ep"]}}, delay=5.0)
    with anyio.fail_after(2.0):
        described = await v._described([album("a"), album("d")], slow, whole=True, wait=0.1)
    # The known facts answer; the unknown album is of unknown type and not recorded.
    assert [d.get("releaseTypes") for d in described] == [["single"], None]
    assert not v._facts_known([album("d")])


class SameName:
    """A catalog with two artists named "Wren": the first has "Common Ground" only, the
    second "Common Ground" and "Signal Fire"."""

    key = "demo"
    region = "xx"

    def __init__(self) -> None:
        self.artists = (
            CatalogArtist(CatalogRef("demo", "1"), "Wren"),
            CatalogArtist(CatalogRef("demo", "2"), "Wren"),
        )

    async def search(self, term: str, limit: int) -> SearchResults:
        return SearchResults(artists=self.artists)

    async def artist_releases(self, ident: str) -> tuple[CatalogRelease, ...]:
        titles = ["Common Ground"] if ident == "1" else ["Common Ground", "Signal Fire"]
        return tuple(
            CatalogRelease(
                CatalogRef("demo", f"{ident}{n}"),
                t,
                "Wren",
                ReleaseKind.ALBUM,
                "2020",
                artist_refs=(CatalogRef("demo", ident),),
            )
            for n, t in enumerate(titles)
        )


@pytest.mark.parametrize("first", ["narrow", "full"])
async def test_a_same_name_artist_is_resolved_from_all_the_artist_s_albums(first: str) -> None:
    """Two accounts open the artist's folder, in either order: one's selection holds only
    the album both artists have, the other's both. Both resolve the same artist - the one
    with both titles - from the artist's whole page, not from their selections."""
    v = views()
    catalog = SameName()
    page = [album("x", "Common Ground"), album("y", "Signal Fire")]

    async def everything() -> list[dict[str, Any]]:
        return page

    selections = {"narrow": [page[0]], "full": page}
    for which in (first, "full" if first == "narrow" else "narrow"):
        found = await v._discography(catalog, "Wren", selections[which], everything)  # type: ignore[arg-type]
        assert {r.ref.id for r in found} == {"20", "21"}, which
        assert not isinstance(found, PartialReleases)


async def test_without_the_artist_s_page_the_result_is_not_kept_for_others() -> None:
    async def unreadable() -> None:
        return None

    found = await views()._discography(
        SameName(),  # type: ignore[arg-type]
        "Wren",
        [album("x", "Common Ground")],
        unreadable,
    )
    assert isinstance(found, PartialReleases)  # (``_saved_for`` saves no partial list)


async def test_one_page_read_serves_every_consumer_within_the_deadline() -> None:
    """The artist's page is read once for a request, however many ask for it, and no
    longer than the request's deadline allows."""
    from shijhon.views.additions import _Once

    reads: list[int] = []

    async def slow() -> dict[str, dict[str, Any]]:
        reads.append(1)
        await anyio.sleep(5.0)
        return {"a": {"id": "a"}}

    page = _Once(slow, lambda: 0.2)
    results: list[Any] = []

    async def ask() -> None:
        results.append(await page.get())

    with anyio.fail_after(2.0):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(ask)
            tasks.start_soon(ask)
    assert reads == [1] and results == [None, None]
    assert await page.albums() is None  # (asked again: the same, no new read)
    assert reads == [1]


async def test_no_artist_to_decide_reads_no_page() -> None:
    """Without two catalog artists of the name there is nothing to decide: the artist's
    page is not read."""

    class Nobody(SameName):
        async def search(self, term: str, limit: int) -> SearchResults:
            return SearchResults(artists=self.artists[:0])

    class One(SameName):
        async def search(self, term: str, limit: int) -> SearchResults:
            return SearchResults(artists=self.artists[1:])

    asked: list[int] = []

    async def everything() -> list[dict[str, Any]]:
        asked.append(1)
        return []

    assert await views()._discography(Nobody(), "Wren", [], everything) == ()  # type: ignore[arg-type]
    found = await views()._discography(One(), "Wren", [], everything)  # type: ignore[arg-type]
    assert {r.ref.id for r in found} == {"20", "21"}
    assert asked == []


def artist_answer(albums: list[dict[str, Any]]) -> Any:
    import json

    from shijhon.views.answers import LibraryAnswer

    body = {"subsonic-response": {"status": "ok", "artist": {"id": "ar1", "name": "Wren",
                                                              "album": albums}}}  # fmt: skip
    return LibraryAnswer(200, [(b"content-type", b"application/json")], json.dumps(body).encode())


async def page_of_artist(
    v: CatalogAdditions, shown_albums: list[dict[str, Any]], service: Any
) -> Any:
    """A library artist's page through ``_with_releases``: ``shown_albums`` the caller's
    answer shows, ``service`` what Shijhon's service account reads of the artist."""
    from types import SimpleNamespace

    from shijhon.proxy.params import RestCall

    v.navidrome = SimpleNamespace(subsonic=service)  # type: ignore[assignment]
    call = RestCall.build("getArtist", "GET", b"/rest/getArtist", b"id=ar1", [], None)
    catalog = v.catalog
    assert catalog is not None

    def releases(owned: Any, name: str, page: Any) -> Any:
        return v._discography(catalog, name, owned, page)

    return await v._with_releases(
        call, artist_answer(shown_albums), releases, "name:{}", ("x", "app"), False
    )


@pytest.mark.parametrize("first", ["narrow", "wide"])
async def test_the_name_stands_for_the_same_artist_whoever_opens_the_page_first(
    first: str,
) -> None:
    """Two accounts whose answers show different albums of the artist (other grants, other
    selections) open its page in either order: the artist its name stands for
    (``getTopSongs``) is decided from the service account's page, the same for both."""
    from unittest.mock import AsyncMock

    from shijhon.views.shown import ShownArtists

    v = CatalogAdditions(SameName(), None, None)  # type: ignore[arg-type]
    v.shown = ShownArtists()
    everything = [album("x", "Common Ground"), album("y", "Signal Fire")]
    service = AsyncMock(return_value={"artist": {"album": everything}})
    shows = {"narrow": everything[:1], "wide": everything}
    for which in (first, "wide" if first == "narrow" else "narrow"):
        await page_of_artist(v, shows[which], service)
        found = v.shown.find("Wren")
        assert found is not None and found.id == "2", which


async def test_a_list_decided_without_its_evidence_names_no_artist() -> None:
    """When the service account's page cannot be read, the same-name artist chosen from
    one account's albums is neither saved nor taken as the artist the name stands for."""
    from unittest.mock import AsyncMock

    from shijhon.navidrome.client import NavidromeError
    from shijhon.views.shown import ShownArtists

    v = CatalogAdditions(SameName(), None, None)  # type: ignore[arg-type]
    v.shown = ShownArtists()
    service = AsyncMock(side_effect=NavidromeError("getArtist: unavailable"))
    await page_of_artist(v, [album("x", "Common Ground")], service)
    assert v.shown.find("Wren") is None

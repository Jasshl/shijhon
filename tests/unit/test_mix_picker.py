"""Starting a mix from a link, a collection match or a catalog search."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import pytest
from starlette.requests import Request

from shijhon.catalog.base import CatalogError, SearchResults
from shijhon.catalog.model import CatalogArtist, CatalogRef, CatalogTrack
from shijhon.collection.contracts import CollectionError
from shijhon.dashboard.auth import Session
from shijhon.dashboard.picker import LIMIT, Pages, prefill, songs_text
from shijhon.dashboard.playlists import definition
from shijhon.playlists.model import Suggestion
from tests.unit.test_collection_workspace import Dashboard

OWNER = Session("hash", "Listener", "private-form-token", 0, "my-account")


def query(term, token=OWNER.csrf):
    return Request(
        {
            "type": "http",
            "method": "GET",
            "query_string": urlencode({"q": term}).encode(),
            "headers": [(b"x-shijhon-page", token.encode())],
        }
    )


def test_one_starting_point_cannot_set_other_rules_or_smuggle_in_more_music():
    assert prefill({"artist": " Copper Wren ", "refresh": "daily", "preset": "on_repeat"}) == {
        "seed_artists": "Copper Wren"
    }
    choice = {"artist": "A | B", "song": 'The "Letter"', "album": "North | South"}
    posted = prefill(choice)
    assert set(posted) == {"seed_songs"}
    song = definition({"name": "By hand", **posted}).seed_songs[0]
    assert (song.artist, song.title, song.album) == tuple(choice.values())
    edit = [song, Suggestion(artist="C", title="Wren", version="Alternative")]
    assert definition({"name": "By hand", "seed_songs": songs_text(edit)}).seed_songs == edit
    for invalid in (
        {"artist": "A\nB"},
        {"artist": "A", "song": "X\nB|Y"},
        {"artist": "A", "song": ""},
        {"artist": "A", "song": "B", "album": "Hide\u202ethis"},
        {"artist": "X" * 301},
        {"song": "No artist"},
    ):
        assert prefill(invalid) == {}


@pytest.mark.anyio
async def test_personal_collection_first_and_matches_are_ready_to_paste():
    async def browse(owner, library, query):
        assert (owner, library) == (OWNER.user_id, "1")
        assert query.pool == "personal" and query.view == "all"
        assert query.search == "Fog" and query.limit == LIMIT
        row = {"artist": "Fog Harbor", "artwork_id": "ar-cover 1"}
        if query.scope == "song":
            row.update(title="Winter Fog", album="Dusk", item_key="persistent-key")
        return {"rows": [row]}

    native = {
        "track_key": "persistent-key",
        "id": "native-song",
        "title": "Winter Fog",
        "artist": "Fog Harbor",
        "album": "Dusk",
        "duration": 120,
    }
    store = SimpleNamespace(fetchall=AsyncMock(return_value=[native]))
    dashboard = Dashboard(SimpleNamespace(browse=browse, store=store))
    dashboard.path = "/here/shijhon"

    def cover(csrf, kind, ref):
        assert csrf == OWNER.csrf
        return f"/here/shijhon/artwork/{kind}/{ref}"

    def reference(session, track):
        assert session is OWNER
        return "sealed-" + track["id"]

    dashboard.env.globals["song_ref"] = reference
    dashboard.env.globals["artwork_path"] = cover
    ref = CatalogRef("demo", "1")
    found = SearchResults(
        artists=(CatalogArtist(ref, "Fog Harbor"), CatalogArtist(ref, "Various Artists")),
        songs=(
            CatalogTrack(ref, "Winter Fog", "FOG HARBOR", 100, album_title="Dusk"),
            CatalogTrack(ref, "See | Fog", "Copper Wren", 100),
            CatalogTrack(ref, "Bad\nname", "Copper Wren", 100),
        ),
    )
    dashboard.services.catalog = SimpleNamespace(search=AsyncMock(return_value=found))
    result = await Pages(dashboard).results(query("Fog"), OWNER)
    assert result.headers["cache-control"] == "no-store"
    assert OWNER.csrf not in result.body.decode()
    matches = json.loads(result.body)
    assert not matches["warning"]
    assert [row["value"] for row in matches["artists"]] == ["Fog Harbor"]
    assert [row["source"] for row in matches["songs"]] == ["Collection", "Catalog"]
    assert matches["artists"][0]["artwork"] == "/here/shijhon/collection/artwork/ar-cover%201"
    assert matches["songs"][1]["artwork"] == "/here/shijhon/artwork/song/demo:1"
    assert [row["preview"] for row in matches["songs"]] == [
        "/here/shijhon/songs/sealed-native-song",
        "/here/shijhon/songs/sealed-sh.tr.demo.1",
    ]
    values = "\n".join(row["value"] for row in matches["songs"])
    assert [
        song.title for song in definition({"name": "By hand", "seed_songs": values}).seed_songs
    ] == ["Winter Fog", "See | Fog"]


@pytest.mark.anyio
async def test_search_is_bounded_and_unavailable_sources_do_not_leak_details():
    collection = SimpleNamespace(browse=AsyncMock(side_effect=CollectionError("private message")))
    dashboard = Dashboard(collection)
    ref = CatalogRef("demo", "1")
    found = SearchResults(artists=tuple(CatalogArtist(ref, f"Artist {i}") for i in range(50)))
    catalog = SimpleNamespace(search=AsyncMock(return_value=found))
    dashboard.services.catalog = catalog
    pages = Pages(dashboard)
    for term in (" ", "X" * 201, "two\nlines"):
        assert (await pages.results(query(term), OWNER)).status_code == 400
    for token in ("", "another-session"):
        assert (await pages.results(query("Artist", token), OWNER)).status_code == 403
    collection.browse.assert_not_awaited()
    catalog.search.assert_not_awaited()
    result = await pages.results(query("Artist"), OWNER)
    catalog.search.assert_awaited_once_with("Artist", LIMIT)
    payload = json.loads(result.body)
    assert len(payload["artists"]) == LIMIT and "collection" in payload["warning"]
    catalog.search.side_effect = CatalogError("unavailable", "private reason")
    result = await pages.results(query("Artist"), OWNER)
    assert "private" not in result.body.decode()
    assert "catalog" in json.loads(result.body)["warning"]

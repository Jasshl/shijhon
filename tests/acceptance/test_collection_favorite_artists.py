"""Favorited artists in Your library's artist lists, against Navidrome 0.65.0 with two
music folders: an artist stays listed while Navidrome has its entry in the configured
folder, credited on a song there or not - in the apps' indexes for that folder or for
both, and in the native website's artist list - as the account's own reads of its
favorites (an app's, or the website's with its sign-in) found it."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest

from tests.conftest import NavidromeFactory
from tests.harness.collection_app import CollectionApp
from tests.harness.library import Album, Track, simple_album, write_album
from tests.harness.navidrome import NavidromeInstance, SubsonicClient
from tests.harness.running import RunningServer, running

PASSWORD = "fixture-password"
ARCHIVE = Album(
    "Archive Main",
    "Archive Record",
    (
        Track("Archive Opening", 1),
        Track("Guest Turn", 2, artists=("Archive Guest",)),
        Track("Archive Closing", 3),
    ),
)
HIDDEN = simple_album("Hidden Performer", "Hidden Record", 2)
OTHER = simple_album("Other Performer", "Other Record", 2)


class Folders:
    def __init__(
        self, nd: NavidromeInstance, app: CollectionApp, proxy: RunningServer, other: int
    ) -> None:
        self.nd, self.app, self.proxy, self.other = nd, app, proxy, other
        self.client = nd.client("fan", PASSWORD).with_base(proxy.base_url)
        self.token = nd.login("fan", PASSWORD)["token"]

    def artists(self, *folders: int, call: str = "getArtists") -> set[str]:
        params: dict[str, Any] = {"musicFolderId": list(folders)} if folders else {}
        answer = self.client.ok(call, params)
        index = (answer.get("artists") or answer.get("indexes") or {}).get("index") or []
        return {str(a["name"]) for i in index for a in i.get("artist") or []}

    def website(self, **params: Any) -> set[str]:
        return {str(a["name"]) for a in self.website_rows(**params)}

    def website_rows(self, **params: Any) -> list[dict[str, Any]]:
        deadline = time.monotonic() + 8
        while True:
            response = httpx.get(
                self.proxy.base_url + "/api/artist",
                params={"_sort": "name", "_order": "ASC", "_start": 0, "_end": 100, **params},
                headers={"x-nd-authorization": "Bearer " + self.token},
                timeout=10,
            )
            if response.status_code != 503 or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        assert response.status_code == 200, response.text
        rows: list[dict[str, Any]] = response.json()
        names = [str(a["name"]) for a in rows]
        assert len(names) == len(set(names)), names  # (one Navidrome lists too, once)
        assert response.headers["x-total-count"] == str(len(names))
        return rows

    def read_again(self) -> None:
        """The account's favorites read again at its next request."""
        reasons = self.app.reasons
        assert reasons is not None
        self.proxy.call(lambda: _due(reasons))


async def _due(reasons: Any) -> None:
    reasons._due.clear()


def eventually(check: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 10
    while not check():
        assert time.monotonic() < deadline
        time.sleep(0.1)


@pytest.fixture(scope="module")
def folders(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Folders]:
    nd = navidrome_factory()
    archive = write_album(nd.music, ARCHIVE)
    write_album(nd.music, HIDDEN)
    other_path = nd.root / "other-music"
    other_path.mkdir()
    write_album(other_path, OTHER)
    other = int(
        nd.native("POST", "library", json={"name": "Other", "path": str(other_path)}).json()["id"]
    )
    nd.scan(full=True)
    owner = nd.create_user("fan", PASSWORD)
    nd.native("PUT", "user/" + owner + "/library", json={"libraryIds": [1, other]})
    direct = nd.client("fan", PASSWORD)
    ids = artist_ids(direct)
    for name in ("Archive Guest", "Hidden Performer", "Other Performer"):
        direct.ok("star", {"artistId": ids[name]})
    # The guest's only song goes: Navidrome keeps its entry, starred, with no album.
    archive[1].unlink()
    nd.scan(full=True)
    starred = direct.ok("getStarred2", {"musicFolderId": 1})["starred2"]
    assert {a["name"] for a in starred.get("artist", [])} == {"Archive Guest", "Hidden Performer"}
    songs = [
        s
        for s in nd.native(
            "GET", "song", params={"_start": 0, "_end": 500, "_sort": "id", "missing": "false"}
        ).json()
        if s["libraryId"] == 1
    ]
    app = CollectionApp(
        nd, tmp_path_factory.mktemp("favorite-artists"), songs, wait=2, removed=True,
        service=True, favorites=True,
    )  # fmt: skip
    # Your library keeps Archive Record (its originals) and not Hidden Record.
    app.originals = {s["id"] for s in songs if s["album"] == ARCHIVE.title}
    with running(app) as proxy:
        yield Folders(nd, app, proxy, other)


def artist_ids(client: SubsonicClient) -> dict[str, str]:
    index = client.ok("getArtists")["artists"].get("index") or []
    found = {str(a["name"]): str(a["id"]) for i in index for a in i.get("artist") or []}
    answer = client.ok("search3", {"query": "Archive Guest", "artistCount": 5})
    for artist in answer["searchResult3"].get("artist") or []:
        found[str(artist["name"])] = str(artist["id"])
    return found


def test_an_app_lists_a_favorited_artist_for_its_folder_and_for_both(folders: Folders) -> None:
    """Archive Guest is credited on no song any more, Hidden Performer only on a song Your
    library does not keep: both stay, for the configured folder and beside the other
    one, asked without a folder or with both."""
    kept = {"Archive Main", "Archive Guest", "Hidden Performer"}
    eventually(lambda: folders.artists(1) >= kept)  # (the first read is waited for, briefly)
    assert folders.artists(1, call="getIndexes") >= kept
    both = folders.artists()
    assert both >= kept | {"Other Performer"}
    assert folders.artists(1, folders.other) == both


def test_the_website_lists_favorited_artists_with_and_without_songs(folders: Folders) -> None:
    eventually(lambda: {"Archive Guest", "Hidden Performer"} <= folders.website(library_id=1))
    assert {"Archive Guest", "Hidden Performer"} <= folders.website()
    assert "Archive Guest" in folders.website(name="guest")
    assert "Archive Guest" not in folders.website(name="hidden")


def test_the_website_s_own_read_learns_the_artists(folders: Folders) -> None:
    """An account that only uses the website: its read (with its sign-in) learns an
    artist starred at Navidrome, and one taken back there goes."""
    direct = folders.nd.client("fan", PASSWORD)
    ids = artist_ids(direct)
    direct.ok("unstar", {"artistId": ids["Archive Guest"]})
    folders.read_again()
    eventually(lambda: "Archive Guest" not in folders.website(library_id=1))
    direct.ok("star", {"artistId": ids["Archive Guest"]})
    folders.read_again()
    eventually(lambda: "Archive Guest" in folders.website(library_id=1))
    assert "Archive Guest" in folders.artists(1)


def test_count_sorts_list_the_same_artists_as_the_name_sort(folders: Folders) -> None:
    """Sorted by album or song count, the website lists the favorited artist with no
    selected song too, counting none."""
    eventually(lambda: "Archive Guest" in folders.website(library_id=1))
    named = folders.website(library_id=1)
    for sort in ("album_count", "song_count"):
        for order in ("ASC", "DESC"):
            rows = folders.website_rows(library_id=1, _sort=sort, _order=order)
            assert {str(r["name"]) for r in rows} == named, (sort, order)
            [guest] = [r for r in rows if r["name"] == "Archive Guest"]
            assert not guest.get("albumCount") and not guest.get("songCount"), guest


def test_the_website_s_own_filters_apply_to_favorited_artists(folders: Folders) -> None:
    """A role filter lists a favorited artist only with that role from Navidrome, and
    ``starred=false`` none of them."""
    eventually(lambda: "Archive Guest" in folders.website(library_id=1))
    favorites = {"Archive Guest", "Hidden Performer"}
    assert not folders.website(library_id=1, role="composer") & favorites
    unstarred = folders.website(library_id=1, starred="false")
    assert not unstarred & favorites and "Archive Main" in unstarred
    assert "Archive Guest" in folders.website(library_id=1, starred="true")

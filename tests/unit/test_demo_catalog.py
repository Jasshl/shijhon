"""The demo catalog: which licenses it uses, how it reads the Archive's items, what it
answers as an add-on, and its manners toward the Archive. The Archive is a stand-in with
invented releases (``tests/harness/fake_archive.py``); nothing here uses the network."""

from __future__ import annotations

import time
from email.utils import formatdate
from itertools import pairwise
from typing import Any

import anyio
import httpx
import pytest

from shijhon.demo import NAME, SERVICE_ID
from shijhon.demo.addon import DemoAddon, artist_id, artist_name
from shijhon.demo.archive import (
    Archive,
    Paced,
    Service,
    Unavailable,
    license_of,
    read_item,
    track_id,
)
from tests.harness import fake_archive
from tests.harness.fake_archive import FakeArchive

BASE_URL = "http://demo.test"


class _Stream:
    def __init__(self, data: dict[str, Any]) -> None:
        self.url, self.format = data["url"], data.get("format")
        self.transport = "direct"


class Addon:
    """The add-on's answers as a client asks for them (Shijhon's own client reads the same
    JSON)."""

    def __init__(self, base: str, settings: dict[str, Any], http: httpx.AsyncClient) -> None:
        self.base, self.http = base, http

    async def _json(self, path: str, **params: Any) -> Any:
        answer = await self.http.get(f"{self.base}/{path}", params=params or None)
        if answer.status_code != 200:
            raise httpx.HTTPStatusError(
                str(answer.status_code), request=answer.request, response=answer
            )
        return answer.json()

    async def manifest(self) -> dict[str, Any]:
        found: dict[str, Any] = await self._json("manifest.json")
        return found

    async def search(self, term: str, limit: int | None = None) -> Any:
        return await self._json("search", q=term, **({"limit": limit} if limit else {}))

    async def album(self, ident: str) -> Any:
        return await self._json(f"album/{ident}")

    async def artist(self, ident: str) -> Any:
        return await self._json(f"artist/{ident}")

    async def catalog_track(self, ident: str) -> Any:
        return await self._json(f"catalog/track/{ident}")

    async def catalog_isrc(self, isrc: str) -> Any:
        return await self._json(f"catalog/isrc/{isrc}")

    async def catalog_releases(self, ident: str, cursor: str) -> Any:
        return await self._json(f"catalog/artist/{ident}/releases", cursor=cursor)

    async def stream(self, ident: str) -> _Stream:
        return _Stream(await self._json(f"stream/{ident}"))


def client_of(demo: DemoAddon) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=demo.app))


pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    ("url", "name", "normal"),
    [
        ("http://creativecommons.org/licenses/by/3.0/", "CC BY 3.0", "licenses/by/3.0/"),
        ("https://creativecommons.org/licenses/by-sa/4.0/", "CC BY-SA 4.0", "licenses/by-sa/4.0/"),
        ("http://creativecommons.org/licenses/by-nd/2.5/", "CC BY-ND 2.5", "licenses/by-nd/2.5/"),
        ("http://creativecommons.org/licenses/by/2.0/uk/", "CC BY 2.0 UK", "licenses/by/2.0/uk/"),
        ("https://creativecommons.org/licenses/by/4.0/legalcode", "CC BY 4.0", "licenses/by/4.0/"),
        (
            "https://creativecommons.org/licenses/by/4.0/legalcode.en",
            "CC BY 4.0",
            "licenses/by/4.0/",
        ),
        (
            "http://creativecommons.org/licenses/by-sa/2.1/jp/",
            "CC BY-SA 2.1 JP",
            "licenses/by-sa/2.1/jp/",
        ),
        ("http://creativecommons.org/licenses/by/1.0/", "CC BY 1.0", "licenses/by/1.0/"),
        # The NonCommercial ones too: noncommercial use only, which the README says.
        ("http://creativecommons.org/licenses/by-nc/3.0/", "CC BY-NC 3.0", "licenses/by-nc/3.0/"),
        (
            "http://creativecommons.org/licenses/by-nc-sa/3.0/",
            "CC BY-NC-SA 3.0",
            "licenses/by-nc-sa/3.0/",
        ),
        (
            "http://creativecommons.org/licenses/by-nc-nd/2.5/",
            "CC BY-NC-ND 2.5",
            "licenses/by-nc-nd/2.5/",
        ),
        ("https://creativecommons.org/licenses/by-nc/4.0/", "CC BY-NC 4.0", "licenses/by-nc/4.0/"),
        ("https://creativecommons.org/licenses/by/4.0/deed.en", "CC BY 4.0", "licenses/by/4.0/"),
        ("http://creativecommons.org/publicdomain/zero/1.0/", "CC0 1.0", "publicdomain/zero/1.0/"),
    ],
)
def test_the_licenses_served_are_read(url: str, name: str, normal: str) -> None:
    found = license_of(url)
    assert found is not None
    assert (found.name, found.url) == (name, f"https://creativecommons.org/{normal}")
    assert license_of([url]) == found  # (the Archive may list a field's values)
    assert license_of([url, url]) is None  # ... two declarations are none to rely on


@pytest.mark.parametrize(
    "url",
    [
        "http://creativecommons.org/licenses/sampling+/1.0/",
        # No license at all: a statement about a work's status, which grants nothing.
        "https://creativecommons.org/publicdomain/mark/1.0/",
        # Versions and ports that Creative Commons never published.
        "https://creativecommons.org/licenses/by/9.9/",
        "https://creativecommons.org/licenses/by/3.5/",
        "https://creativecommons.org/licenses/by/2.1/",
        "https://creativecommons.org/licenses/by/2.1/de/",
        "https://creativecommons.org/licenses/by/4.0/uk/",
        "https://creativecommons.org/licenses/by/3.0/zz/",
        "https://creativecommons.org/licenses/by/3.0/anything/",
        "https://creativecommons.org/publicdomain/zero/2.0/",
        "https://creativecommons.org/licenses/BY/4.0/",
        "https://creativecommons.org/licenses/by/4.0/deed.en/extra",
        "http://creativecommons.org/licenses/publicdomain/",
        "https://creativecommons.org/licenses/by/",
        "https://example.invalid/creativecommons.org/licenses/by/3.0/",
        "https://creativecommons.org.example.invalid/licenses/by/3.0/",
        "https://creativecommons.org/licenses/by/3.0/ and more",
        "http://www.gnu.org/licenses/gpl.html",
        "",
        None,
        3,
        [],
    ],
)
def test_every_other_license_is_left_out(url: Any) -> None:
    assert license_of(url) is None


def test_an_item_is_read_as_a_release_with_its_tracks() -> None:
    items = fake_archive.invented()
    lanterns = read_item(items["mun014_paper_lanterns"])
    assert lanterns is not None
    # The catalog number and the artist's name around the title are left out.
    assert (lanterns.title, lanterns.artists) == ("Paper Lanterns", ("Hollow Pines",))
    assert (lanterns.date, lanterns.license.name) == ("2014-03-02", "CC BY 3.0")
    assert lanterns.page == "https://archive.org/details/mun014_paper_lanterns"
    assert (lanterns.label, lanterns.genres) == ("Munin Tapes", ("Ambient",))
    assert [(t.number, t.title, t.seconds) for t in lanterns.tracks] == [
        (1, "First Light", 187.4),
        (2, "Paper Lanterns", 252.0),  # "04:12"
        (3, "Low Tide", 241.02),
    ]
    # The label's own file is the audio: not the Archive's Ogg or low-bitrate copy.
    assert [t.file for t in lanterns.tracks] == [
        "01_first_light.mp3",
        "02_paper_lanterns.mp3",
        "03_low_tide.mp3",
    ]
    assert {(t.format, t.content_type) for t in lanterns.tracks} == {("mp3", "audio/mpeg")}
    assert lanterns.tracks[2].artist == "Hollow Pines feat. Mira Sol"
    assert lanterns.tracks[0].id == track_id("mun014_paper_lanterns", "01_first_light.mp3")


def test_lossless_uploads_play_as_the_archive_s_flac_and_are_named_by_their_files() -> None:
    rooms = read_item(fake_archive.invented()["three-rooms-live"])
    assert rooms is not None
    assert (rooms.date, rooms.license.name) == ("2019-11-30", "CC0 1.0")
    assert [(t.number, t.title, t.file, t.format) for t in rooms.tracks] == [
        (1, "North Room", "01_North_Room.flac", "flac"),
        (2, "South Room", "02_South_Room.flac", "flac"),
    ]
    assert all(t.artist == "Hollow Pines" for t in rooms.tracks)


def test_tracks_without_numbers_keep_their_files_order() -> None:
    split = read_item(fake_archive.invented()["kiln-split-07"])
    assert split is not None
    assert (split.artist, split.date) == ("Mira Sol, Odd Ferry", "2021")
    assert [(t.number, t.title, t.artist) for t in split.tracks] == [
        (None, "Salt Road", "Mira Sol"),
        (None, "Ferry Lights", "Odd Ferry"),
    ]


def test_what_is_no_usable_release_is_none() -> None:
    items = fake_archive.invented()
    assert read_item(items["noncommercial-lanterns"]) is not None  # (served, with its license)
    assert read_item(items["kept-out-unlicensed"]) is None
    assert read_item(items["kept-out-mark"]) is None
    # An item the Archive withdrew from view, though it still answers with its record.
    assert read_item({**items["mun014_paper_lanterns"], "is_dark": True}) is None
    assert read_item({}) is None and read_item(None) is None and read_item([1]) is None
    lanterns = items["mun014_paper_lanterns"]
    elsewhere = {**lanterns, "metadata": {**lanterns["metadata"], "collection": ["opensource"]}}
    assert read_item(elsewhere) is None
    texts = {**lanterns, "metadata": {**lanterns["metadata"], "mediatype": "texts"}}
    assert read_item(texts) is None
    silent = {**lanterns, "files": [{"name": "notes.txt", "source": "original", "format": "Text"}]}
    assert read_item(silent) is None
    # A track without a length is left out (a placeholder is a file of the song's length).
    files = [dict(f) for f in lanterns["files"]]
    for file in files:
        if file["name"].startswith("02_"):
            file.pop("length", None)
    shorter = read_item({**lanterns, "files": files})
    assert shorter is not None and [t.title for t in shorter.tracks] == ["First Light", "Low Tide"]
    assert shorter.incomplete and not read_item(lanterns).incomplete  # type: ignore[union-attr]
    hostile = {**lanterns, "files": [None, 3, {"name": 5}, {"format": "VBR MP3"}, *files]}
    assert read_item(hostile) is not None


def addon_with(archive: FakeArchive) -> tuple[DemoAddon, httpx.AsyncClient]:
    """The demo catalog's add-on over the stand-in Archive, and a client that talks to it as
    Shijhon's add-on clients do."""
    demo = DemoAddon()
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(archive.handler))
    demo._http, demo._archive = upstream, Archive(upstream, Service())
    demo.archive.paced = Paced(apart=0.0)
    return demo, client_of(demo)


async def test_it_is_an_add_on_with_a_catalog_and_audio() -> None:
    archive = FakeArchive()
    demo, http = addon_with(archive)
    try:
        addon = Addon(BASE_URL, {}, http)
        manifest = await addon.manifest()
        assert (manifest["id"], manifest["name"]) == (SERVICE_ID, NAME)
        assert manifest["resources"] == ["search", "catalog", "fullcatalog", "stream"]
        # The full-catalog extension, without an identity of its own.
        assert manifest["fullCatalog"] == {"clientArtwork": True}
        assert "allowDownloads" not in manifest  # (downloads allowed)
        assert "BY-NC" in manifest["description"]

        found = await addon.search("lanterns", 10)
        assert sorted(a["id"] for a in found["albums"]) == [
            "mun014_paper_lanterns",
            "noncommercial-lanterns",
        ]
        assert [a["name"] for a in found["artists"]] == ["Hollow Pines"]
        # The songs the search names come first, then the albums' others in order.
        assert [t["title"] for t in found["tracks"]][:1] == ["Paper Lanterns"]
        assert (
            "search (lanterns) AND collection:netlabels AND mediatype:audio AND licenseurl:("
            in (archive.asked("search")[0])
        )
        # One without a license, and one with only the Public Domain Mark, are in no answer.
        assert (await http.get(f"{BASE_URL}/album/kept-out-unlicensed")).status_code == 404
        assert (await http.get(f"{BASE_URL}/album/kept-out-mark")).status_code == 404
        assert (await http.get(f"{BASE_URL}/album/no-such-item")).status_code == 404
        # A NonCommercial release is served, with its license.
        nc = await addon.album("noncommercial-lanterns")
        assert (nc["license"], nc["licenseUrl"]) == (
            "CC BY-NC-SA 3.0",
            "https://creativecommons.org/licenses/by-nc-sa/3.0/",
        )

        # An album: numbered, complete, credited.
        listed = next(a for a in found["albums"] if a["id"] == "mun014_paper_lanterns")
        album = await addon.album("mun014_paper_lanterns")
        assert listed["title"] == album["title"] == "Paper Lanterns"
        assert (album["artist"], album["releaseDate"]) == ("Hollow Pines", "2014-03-02")
        assert album["trackCount"] == 3 and album["incomplete"] is False
        assert [
            (t["discNumber"], t["trackNumber"], t["title"], t["durationMs"])
            for t in album["tracks"]
        ] == [
            (1, 1, "First Light", 187400),
            (1, 2, "Paper Lanterns", 252000),
            (1, 3, "Low Tide", 241020),
        ]
        assert (album["license"], album["licenseUrl"], album["sourceUrl"]) == (
            "CC BY 3.0",
            "https://creativecommons.org/licenses/by/3.0/",
            "https://archive.org/details/mun014_paper_lanterns",
        )
        assert (listed["license"], listed["licenseUrl"]) == (album["license"], album["licenseUrl"])
        assert album["label"] == "Munin Tapes" and album["genres"] == ["Ambient"]
        split = await addon.album("kiln-split-07")
        assert all("trackNumber" not in t for t in split["tracks"])
        names = [(await addon.artist(a["id"]))["name"] for a in split["artists"]]
        assert names == ["Mira Sol", "Odd Ferry"]

        # One song, and its audio at the Archive.
        own = album["tracks"][0]["id"]
        assert own == track_id("mun014_paper_lanterns", "01_first_light.mp3")
        track = await addon.catalog_track(own)
        assert (track["title"], track["album"]) == (
            "First Light",
            {"id": "mun014_paper_lanterns", "title": "Paper Lanterns"},
        )
        stream = await addon.stream(own)
        assert stream.url == "https://archive.org/download/mun014_paper_lanterns/01_first_light.mp3"
        assert stream.format == "mp3"
        assert (
            await http.get(f"{BASE_URL}/stream/mun014_paper_lanterns~000000000000")
        ).status_code == 404
        assert (await http.get(f"{BASE_URL}/stream/nothing")).status_code == 404
        assert await addon.catalog_isrc("ZZSHJ0000001") == {"tracks": []}
    finally:
        await http.aclose()
        await demo.aclose()


async def test_an_artist_is_a_creator_s_name() -> None:
    archive = FakeArchive()
    demo, http = addon_with(archive)
    try:
        addon = Addon(BASE_URL, {}, http)
        ident = artist_id("Hollow Pines")
        assert artist_name(ident) == "Hollow Pines" and ident.isalnum()
        artist = await addon.artist(ident)
        assert (artist["id"], artist["name"]) == (ident, "Hollow Pines")
        assert sorted(a["id"] for a in artist["albums"]) == [
            "mun014_paper_lanterns",
            "noncommercial-lanterns",
            "three-rooms-live",
        ]
        assert [t["title"] for t in artist["topTracks"]][:1] in (["First Light"], ["North Room"])
        assert "releasesNext" not in artist
        # A creator found by a word of the name is not this artist.
        partial = await addon.artist(artist_id("Hollow"))
        assert partial["albums"] == [] and partial["topTracks"] == []
        # A name with signs of the Archive's query language asks for nothing else.
        await addon.artist(artist_id('Odd" OR creator:"Hollow Pines'))
        assert 'creator:"Odd  OR creator: Hollow Pines"' in archive.asked("search")[-1]
        for bad in ("zz", "", "n", "n!!!", artist_id("  spaced  "), "x" + "a" * 26):
            assert artist_name(bad) is None, bad
        assert (await http.get(f"{BASE_URL}/artist/zz")).status_code == 404
        assert (
            await http.get(f"{BASE_URL}/catalog/artist/{ident}/releases?cursor=1")
        ).status_code == 404
        more = await addon.catalog_releases(ident, "2")
        assert more == {"albums": [], "next": None}
    finally:
        await http.aclose()
        await demo.aclose()


async def test_an_artist_s_id_fits_whatever_the_name_and_is_found_again_after_a_restart() -> None:
    # Shijhon carries an add-on's ID in about 180 letters and digits: every ID fits.
    cjk = "\u97f3\u697d\u5bb6" * 11  # 33 characters, 99 bytes
    long = "The Extremely Long Named Orchestra Of " + "Lanterns And Tides " * 6 + "Ensemble"
    for name in ("A", "Hollow Pines", cjk, long, "\u00e9" * 200):
        ident = artist_id(name)
        assert ident.isalnum() and len(ident) <= 170, (name, len(ident))
    assert artist_name(artist_id(cjk)) == cjk  # carried whole
    ident = artist_id(long)
    assert ident[0] == "x" and artist_name(ident) is None
    items = fake_archive.invented()
    lanterns = items["mun014_paper_lanterns"]
    items["mun014_paper_lanterns"] = {
        **lanterns,
        "metadata": {**lanterns["metadata"], "creator": long},
    }
    archive = FakeArchive(items)
    demo, http = addon_with(archive)
    try:
        addon = Addon(BASE_URL, {}, http)
        found = await addon.search("lanterns", 5)
        assert {"id": ident, "name": long} in found["artists"]
        assert (await addon.artist(ident))["name"] == long
        # After a restart nothing was seen: the name is found by how it begins.
        demo._long.clear()
        archive.clear()
        again = await addon.artist(ident)
        assert again["name"] == long and [a["id"] for a in again["albums"]] == [
            "mun014_paper_lanterns"
        ]
        assert (
            "creator:(The Extremely Long Named Orchestra Of Lanterns And Tides"
            in (archive.asked("search")[0])
        )
        # An ID of a long name nobody has is not found.
        other = artist_id(long + " Two")
        demo._long.clear()
        assert (await http.get(f"{BASE_URL}/artist/{other}")).status_code == 404
    finally:
        await http.aclose()
        await demo.aclose()


async def test_answers_are_kept_and_a_busy_archive_is_left_alone() -> None:
    archive = FakeArchive()
    demo, http = addon_with(archive)
    try:
        addon = Addon(BASE_URL, {}, http)
        await addon.search("lanterns", 10)
        await addon.album("mun014_paper_lanterns")
        await addon.search("lanterns", 10)
        await addon.stream(track_id("mun014_paper_lanterns", "01_first_light.mp3"))
        # One search and one item: the album, the second search and the link cost nothing.
        assert sorted(archive.asked()) == sorted(
            [archive.asked("search")[0], "metadata mun014_paper_lanterns",
             "metadata noncommercial-lanterns"]
        )  # fmt: skip
        # A missing item is remembered too.
        for _ in range(2):
            assert (await http.get(f"{BASE_URL}/album/no-such-item")).status_code == 404
        assert archive.asked("metadata").count("metadata no-such-item") == 1

        archive.clear()
        archive.status, archive.retry_after = 429, "120"
        busy = await http.get(f"{BASE_URL}/album/three-rooms-live")
        assert (busy.status_code, busy.headers["retry-after"]) == (429, "120")
        # ... and nothing more is sent until then, whatever is asked.
        again = await http.get(f"{BASE_URL}/search?q=rooms")
        assert again.status_code == 429 and 0 < int(again.headers["retry-after"]) <= 120
        assert archive.asked() == ["refused /metadata/three-rooms-live"]
        demo.archive._busy_until = 0.0
        archive.status, archive.retry_after = 503, None
        assert (await http.get(f"{BASE_URL}/album/three-rooms-live")).headers["retry-after"] == "30"
        demo.archive._busy_until = 0.0
        archive.status = 500
        failed = await http.get(f"{BASE_URL}/album/three-rooms-live")
        assert failed.status_code == 502 and "archive" not in failed.text.lower()
        # What was read before the trouble is still answered.
        assert (await http.get(f"{BASE_URL}/album/mun014_paper_lanterns")).status_code == 200
    finally:
        await http.aclose()
        await demo.aclose()


async def test_an_answer_that_is_no_json_or_too_large_is_no_answer() -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        if "advancedsearch" in str(request.url):
            return httpx.Response(200, content=b"<html>not json</html>")
        return httpx.Response(200, content=b'{"metadata": "' + b"x" * (5 * 1024 * 1024) + b'"}')

    upstream = httpx.AsyncClient(transport=httpx.MockTransport(broken))
    archive = Archive(upstream, Service())
    try:
        with pytest.raises(Unavailable, match="not JSON"):
            await archive.search("anything", 5)
        with pytest.raises(Unavailable, match="too large"):
            await archive.release("some-item")
        assert await archive.search("?!", 5) == ()  # no words: nothing is asked
        assert await archive.release("bad/identifier") is None
        assert await archive.track("no-mark") is None
    finally:
        await upstream.aclose()


async def test_requests_to_the_archive_are_paced() -> None:
    paced, starts = Paced(at_once=2, apart=0.05), []

    async def one() -> None:
        async with paced:
            starts.append(time.monotonic())

    async with anyio.create_task_group() as group:
        for _ in range(4):
            group.start_soon(one)
    gaps = [later - earlier for earlier, later in pairwise(starts)]
    assert len(starts) == 4 and all(gap >= 0.045 for gap in gaps)


def _files(count: int, **more: Any) -> list[dict[str, Any]]:
    return [
        {"name": f"{n:04d}.mp3", "source": "original", "format": "VBR MP3", "length": "100",
         "track": str(n), **more}
        for n in range(1, count + 1)
    ]  # fmt: skip


def test_an_album_that_is_not_all_there_says_so() -> None:
    """More recordings than are read, one without a length, one in no format that plays:
    the album is shown with what it has and marked incomplete, so it never completes an
    album someone owns part of."""
    whole = read_item(fake_archive.item("many", "Many Songs", "Someone", _files(500)))
    assert whole is not None and len(whole.tracks) == 500 and not whole.incomplete
    capped = read_item(fake_archive.item("many", "Many Songs", "Someone", _files(501)))
    assert capped is not None and len(capped.tracks) == 500 and capped.incomplete
    unplayable = [
        *_files(2),
        {"name": "0003.shn", "source": "original", "format": "Shorten", "length": "100"},
        {"name": "cover.jpg", "source": "original", "format": "JPEG"},
        {"name": "notes.pdf", "source": "original", "format": "Text PDF"},
    ]
    partly = read_item(fake_archive.item("partly", "Partly", "Someone", unplayable))
    assert partly is not None and len(partly.tracks) == 2 and partly.incomplete
    # Artwork and texts are no recordings: an album with them alone beside its songs is whole.
    assert not read_item(  # type: ignore[union-attr]
        fake_archive.item("whole", "Whole", "Someone", unplayable[:2] + unplayable[3:])
    ).incomplete
    demo = DemoAddon()
    assert demo._with_tracks(capped)["incomplete"] is True
    assert demo._with_tracks(whole)["incomplete"] is False
    # A waveform upload the Archive derived nothing from plays as it is.
    plain = [{"name": "one.wav", "source": "original", "format": "WAVE", "length": "50"}]
    wave = read_item(fake_archive.item("wave", "Wave", "Someone", plain))
    assert wave is not None and [(t.format, t.content_type) for t in wave.tracks] == [
        ("wav", "audio/wav")
    ]
    # An item with thousands of small files is read in one pass.
    started = time.monotonic()
    big = _files(400) + [
        {"name": f"scan{n}.png", "source": "original", "format": "PNG"} for n in range(4600)
    ]
    assert len(read_item(fake_archive.item("big", "Big", "Someone", big)).tracks) == 400  # type: ignore[union-attr]
    assert time.monotonic() - started < 1.0


def test_a_track_s_id_is_its_recording_s_whatever_copy_plays() -> None:
    wav = {"name": "01_take.wav", "source": "original", "format": "WAVE", "length": "60"}
    mp3 = {"name": "01_take.mp3", "source": "derivative", "format": "VBR MP3",
           "original": "01_take.wav", "length": "60"}  # fmt: skip
    flac = {"name": "01_take.flac", "source": "derivative", "format": "Flac",
            "original": "01_take.wav", "length": "60"}  # fmt: skip
    before = read_item(fake_archive.item("takes", "Takes", "Someone", [wav, mp3]))
    after = read_item(fake_archive.item("takes", "Takes", "Someone", [wav, mp3, flac]))
    assert before is not None and after is not None
    # The Archive derived a FLAC copy later: the same track, now played as that.
    assert [t.id for t in before.tracks] == [t.id for t in after.tracks]
    assert (before.tracks[0].file, after.tracks[0].file) == ("01_take.mp3", "01_take.flac")
    assert before.tracks[0].id == track_id("takes", "01_take.wav") == track_id("takes", "01_take")


def test_discs_and_numbers_are_the_uploader_s_when_every_track_has_them() -> None:
    def song(disc: int, number: int) -> dict[str, Any]:
        return {"name": f"d{disc}t{number}.mp3", "source": "original", "format": "VBR MP3",
                "length": "100", "track": f"{number}/2", "disc": f"{disc}/2",
                "title": f"Disc {disc} Song {number}"}  # fmt: skip

    files = [song(2, 2), song(1, 2), song(2, 1), song(1, 1)]
    double = read_item(fake_archive.item("double", "Double", "Someone", files))
    assert double is not None
    assert [(t.disc, t.number, t.title) for t in double.tracks] == [
        (1, 1, "Disc 1 Song 1"),
        (1, 2, "Disc 1 Song 2"),
        (2, 1, "Disc 2 Song 1"),
        (2, 2, "Disc 2 Song 2"),
    ]
    read = DemoAddon()._with_tracks(double)["tracks"]
    assert [(t["discNumber"], t["trackNumber"]) for t in read] == [
        (1, 1), (1, 2), (2, 1), (2, 2),
    ]  # fmt: skip
    # Two songs in one place: no number is claimed, and the files' names give the order.
    clash = read_item(
        fake_archive.item("clash", "Clash", "Someone", [song(1, 1), song(1, 1) | {"name": "a.mp3"}])
    )
    assert clash is not None and [(t.disc, t.number, t.file) for t in clash.tracks] == [
        (1, None, "a.mp3"),
        (1, None, "d1t1.mp3"),
    ]


async def test_a_busy_archive_stops_requests_already_waiting_and_a_date_is_read() -> None:
    archive = FakeArchive()
    demo, http = addon_with(archive)
    demo.archive.paced = Paced(at_once=1, apart=0.0)
    try:
        archive.status, archive.retry_after = 429, "120"
        answers = []

        async def ask(ident: str) -> None:
            answers.append(await http.get(f"{BASE_URL}/album/{ident}"))

        async with anyio.create_task_group() as group:
            for ident in ("mun014_paper_lanterns", "three-rooms-live", "kiln-split-07", "x1"):
                group.start_soon(ask, ident)
        # Four asked at once, the first was told to wait: the other three were not sent.
        assert [a.status_code for a in answers] == [429] * 4
        assert len(archive.asked()) == 1
        assert all(100 < int(a.headers["retry-after"]) <= 120 for a in answers)
        # A date says how long, too - and a shorter wait named later does not shorten it.
        demo.archive._busy_until = 0.0
        archive.retry_after = formatdate(time.time() + 600, usegmt=True)
        dated = await http.get(f"{BASE_URL}/album/three-rooms-live")
        assert dated.status_code == 429 and 590 <= int(dated.headers["retry-after"]) <= 600
        until = demo.archive._busy_until
        archive.retry_after = "1"
        demo.archive._busy_until = 0.0
        await http.get(f"{BASE_URL}/album/three-rooms-live")
        demo.archive._busy_until = max(demo.archive._busy_until, until)
        again = await http.get(f"{BASE_URL}/album/three-rooms-live")
        assert int(again.headers["retry-after"]) > 500
        # A search whose songs could not be read because the Archive said to wait is
        # answered as that, not as a search without songs.
        demo.archive._busy_until = 0.0
        archive.status = None
        answers.clear()

        def busy_items(request: httpx.Request) -> httpx.Response:
            if "/metadata/" in str(request.url):
                return httpx.Response(429, headers={"retry-after": "30"})
            return archive.handler(request)

        demo.archive.http = httpx.AsyncClient(transport=httpx.MockTransport(busy_items))
        try:
            found = await http.get(f"{BASE_URL}/search?q=lanterns")
            assert (found.status_code, found.headers["retry-after"]) == (429, "30")
        finally:
            await demo.archive.http.aclose()
    finally:
        await http.aclose()
        await demo.aclose()


async def test_the_same_question_asked_at_once_is_sent_once_and_a_gone_item_is_remembered() -> None:
    sent: list[str] = []

    async def slow(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        await anyio.sleep(0.05)
        if request.url.path.endswith("/gone"):
            return httpx.Response(404)
        if request.url.path.endswith("/withdrawn"):
            return httpx.Response(410)
        return FakeArchive().handler(request)

    demo = DemoAddon()
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(slow))
    demo._http, demo._archive = upstream, Archive(upstream, Service())
    demo.archive.paced = Paced(at_once=4, apart=0.0)
    http = client_of(demo)
    try:
        answers: list[httpx.Response] = []

        async def ask(path: str) -> None:
            answers.append(await http.get(f"{BASE_URL}{path}"))

        async with anyio.create_task_group() as group:
            for _ in range(4):
                group.start_soon(ask, "/album/gone")
        # Not there: said as that (not as trouble), asked once, and kept as known.
        assert [a.status_code for a in answers] == [404] * 4 and sent == ["/metadata/gone"]
        assert (await http.get(f"{BASE_URL}/album/gone")).status_code == 404
        assert (await http.get(f"{BASE_URL}/album/withdrawn")).status_code == 404
        assert sent == ["/metadata/gone", "/metadata/withdrawn"]
        sent.clear()
        answers.clear()
        async with anyio.create_task_group() as group:
            for _ in range(3):
                group.start_soon(ask, "/album/mun014_paper_lanterns")
                group.start_soon(ask, "/search?q=rooms")
        assert all(a.status_code == 200 for a in answers)
        assert sorted(sent) == ["/advancedsearch.php", "/metadata/mun014_paper_lanterns",
                                "/metadata/three-rooms-live"]  # fmt: skip
    finally:
        await http.aclose()
        await demo.aclose()


async def test_a_track_s_link_is_the_archive_s_own_address() -> None:
    fake = FakeArchive()
    fake.items["mun014_paper_lanterns"] = {
        **fake.items["mun014_paper_lanterns"],
        "server": "dn42.us.archive.org",
    }
    demo, http = addon_with(fake)
    try:
        addon = Addon(BASE_URL, {}, http)
        first = track_id("mun014_paper_lanterns", "01_first_light.mp3")
        # Whatever node the item's metadata names: the address that always names the
        # Archive's current file.
        assert (await addon.stream(first)).url == (
            "https://archive.org/download/mun014_paper_lanterns/01_first_light.mp3"
        )
    finally:
        await http.aclose()
        await demo.aclose()

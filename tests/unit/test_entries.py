"""Catalog entries' artist references (suite J, units): every one has an ID."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from shijhon.catalog.base import CatalogError, SearchResults
from shijhon.catalog.cache import CachedCatalog
from shijhon.catalog.model import (
    CatalogArtist,
    CatalogRef,
    CatalogRelease,
    CatalogTrack,
    ReleaseKind,
    item_artist,
    parse_item_artist,
)
from shijhon.matching.normalize import fold
from shijhon.proxy import xmlform
from shijhon.proxy.params import RestCall
from shijhon.proxy.responses import encoded
from shijhon.views.entries import album_child, album_entry, artist_entry, song_entry
from shijhon.views.shown import ShownArtists, discography_artist, known_names

A, B = CatalogRef("demo", "1"), CatalogRef("demo", "2")
SONG = CatalogRef("demo", "t1")


def track(artist: str, refs: tuple[CatalogRef, ...] = ()) -> CatalogTrack:
    return CatalogTrack(SONG, "Song", artist, 180_000, artist_refs=refs)


def people(entry: dict[str, object]) -> list[tuple[str, str]]:
    return [(p["name"], p["id"]) for p in entry["artists"]]  # type: ignore[attr-defined,index]


def test_every_artist_reference_has_an_id() -> None:
    library = {fold("Mara Vance"): "lib-mara"}
    # One artist item for the credit: a duo or a band stays one artist.
    assert people(song_entry(track("Ana & Bo", (A,)))) == [("Ana & Bo", "sh.ar.demo.1")]
    # As many items as the credit names: paired, the library's own ID first.
    entry = song_entry(track("Mara Vance feat. Bo", (A, B)), library=library)
    assert people(entry) == [("Mara Vance", "lib-mara"), ("Bo", "sh.ar.demo.2")]
    assert entry["artistId"] == "lib-mara"
    # One item for a credit naming two: the library artist's ID when it is theirs.
    assert people(song_entry(track("Mara Vance feat. Bo", (A,)), library=library)) == [
        ("Mara Vance feat. Bo", "lib-mara")
    ]
    # No artist items at all: references through the song, never a split band name.
    assert people(song_entry(track("Salt, Ash & Ember"))) == [
        ("Salt, Ash & Ember", "sh.ar.demo.t-t1-0")
    ]
    entry = song_entry(track("Solo Singer feat. Guest"))
    assert people(entry) == [
        ("Solo Singer", "sh.ar.demo.t-t1-0"),
        ("Guest", "sh.ar.demo.t-t1-1"),
    ]
    assert entry["albumArtists"] == entry["artists"]
    assert entry["artistId"] == "sh.ar.demo.t-t1-0"
    for key in ("path", "groupings", "works", "movements"):
        assert key in entry
    # On its album, the album artist's name gets the album's artist item.
    album = CatalogRelease(
        CatalogRef("demo", "al"),
        "R",
        "Solo Singer",
        ReleaseKind.ALBUM,
        "2020-02-31",
        artist_refs=(A,),
    )
    entry = song_entry(track("Solo Singer feat. Guest"), album)
    assert people(entry)[0] == ("Solo Singer", "sh.ar.demo.1")
    assert entry["created"] == "2020-02-01T00:00:00Z"  # an impossible day is left out


def test_a_title_naming_a_featured_artist_keeps_the_credit_whole_as_the_tags_do() -> None:
    from shijhon.placeholders.tags import listed_artists

    featured = CatalogTrack(SONG, "Song (feat. Cora)", "Ana & Bo", 180_000, artist_refs=(A, B))
    # The two items may be the duo and Cora: one artist, as the placeholder's tags say.
    assert people(song_entry(featured)) == [("Ana & Bo", "sh.ar.demo.1")]
    assert listed_artists((), featured.artist_refs, featured.artist, featured.title) is None
    plain = CatalogTrack(SONG, "Song", "Ana & Bo", 180_000, artist_refs=(A, B))
    assert people(song_entry(plain)) == [("Ana", "sh.ar.demo.1"), ("Bo", "sh.ar.demo.2")]


def test_item_references_round_trip() -> None:
    ref = item_artist(CatalogRef("demo", "900000001"), "t", 2)
    assert parse_item_artist(ref.id) == ("t", "900000001", 2)
    assert parse_item_artist("900000001") is None and parse_item_artist("x-1-2") is None


class Inner:
    key, region = "demo", "xx"

    def __init__(self) -> None:
        self.asked: list[str] = []

    async def search(self, term: str, limit: int = 20) -> SearchResults:
        return SearchResults()

    async def song(self, song_id: str) -> CatalogTrack:
        ref = CatalogRef("demo", song_id)
        return CatalogTrack(ref, "Song", "X feat. Y", 1, artist_refs=(A, B))

    async def artist(self, artist_id: str) -> CatalogArtist:
        self.asked.append(artist_id)
        return CatalogArtist(CatalogRef("demo", artist_id), "Somebody")

    async def artist_releases(self, artist_id: str) -> tuple[CatalogRelease, ...]:
        self.asked.append(artist_id)
        return ()

    async def aclose(self) -> None:
        return None

    album = songs_by_isrc = artwork = aclose  # not used here


@pytest.mark.anyio
async def test_a_reference_through_a_song_opens_that_song_s_artist() -> None:
    inner = Inner()
    cache = CachedCatalog(inner, ttl=60)  # type: ignore[arg-type]
    assert (await cache.artist(item_artist(SONG, "t", 1).id)).ref == B
    await cache.artist_releases(item_artist(SONG, "t", 0).id)
    assert inner.asked == ["2", "1"]
    with pytest.raises(CatalogError):
        await cache.artist(item_artist(SONG, "t", 5).id)  # the song lists two


class Albums(Inner):
    """A catalog whose album answer lists the artist items its discography leaves out."""

    def __init__(self, refs: tuple[CatalogRef, ...]) -> None:
        super().__init__()
        self.refs = refs

    async def album(self, album_id: str) -> CatalogRelease:  # type: ignore[override]
        return replace(single("Kali Fen & Orrin Pike"), artist_refs=self.refs)


@pytest.mark.anyio
async def test_the_other_artist_of_a_cut_credit_opens_through_the_album() -> None:
    entry = album_entry(single("Kali Fen & Orrin Pike"), names={A: "Kali Fen"}.get)
    other = entry["artists"][1]["id"].removeprefix("sh.ar.demo.")
    # The album's own answer lists both: its second item, that artist's own page.
    assert (await CachedCatalog(Albums((A, B)), ttl=60).artist(other)).ref == B  # type: ignore[arg-type]
    # It lists one: the page of that one, as for any credit naming more than it lists.
    assert (await CachedCatalog(Albums((A,)), ttl=60).artist(other)).ref == A  # type: ignore[arg-type]


def test_a_song_whose_album_is_not_known_has_its_own_cover() -> None:
    """A catalog that names a song's album by title only: no album ID, and the
    song's own artwork as its cover, named as Navidrome names a song's."""
    ref = CatalogRef("demo", "900")
    track = CatalogTrack(ref, "Song", "Artist", 200_000, album_title="Album")
    bare = song_entry(track)
    assert "albumId" not in bare and "parent" not in bare and "coverArt" not in bare
    assert bare["album"] == "Album"
    shown = song_entry(
        CatalogTrack(ref, "Song", "Artist", 200_000, artwork_template="https://covers.invalid/a")
    )
    assert shown["coverArt"] == "mf-sh.tr.demo.900" and "albumId" not in shown
    with_album = song_entry(
        CatalogTrack(
            ref,
            "Song",
            "Artist",
            200_000,
            album=CatalogRef("demo", "800"),
            artwork_template="https://covers.invalid/a",
        )
    )
    assert with_album["coverArt"] == "al-sh.al.demo.800"  # its album's, as before


ALBUM = CatalogRef("demo", "al")


def single(credit: str, refs: tuple[CatalogRef, ...] = (A,)) -> CatalogRelease:
    """A release as a discography lists it: its credit and one artist item, no names."""
    return CatalogRelease(ALBUM, "Devour", credit, ReleaseKind.SINGLE, "2031", artist_refs=refs)


def test_a_joined_credit_is_cut_around_its_one_artist_item_s_known_name() -> None:
    names = {A: "Kali Fen"}.get
    entry = album_entry(single("Kali Fen & Orrin Pike"), names=names)
    # The item's artist by its own ID; the other through the album, which the artist view
    # resolves from the album's artist items (``CachedCatalog._real_artist``).
    assert people(entry) == [("Kali Fen", "sh.ar.demo.1"), ("Orrin Pike", "sh.ar.demo.a-al-1")]
    assert (entry["artist"], entry["displayArtist"]) == ("Kali Fen & Orrin Pike",) * 2
    assert entry["artistId"] == "sh.ar.demo.1"
    # In any place of the credit, with the credit's own spelling.
    entry = album_entry(single("Orrin Pike x KALI FEN"), names=names)
    assert people(entry) == [("Orrin Pike", "sh.ar.demo.a-al-0"), ("KALI FEN", "sh.ar.demo.1")]
    # Without the item's name the credit stays one artist, as before.
    assert people(album_entry(single("Kali Fen & Orrin Pike"))) == [
        ("Kali Fen & Orrin Pike", "sh.ar.demo.1")
    ]


def test_the_library_s_artists_of_a_cut_credit_link_to_the_library() -> None:
    library = {fold("Kali Fen"): "lib-kali", fold("Orrin Pike"): "lib-orrin"}
    entry = album_entry(single("Kali Fen & Orrin Pike"), library=library, names={A: "Kali Fen"}.get)
    assert people(entry) == [("Kali Fen", "lib-kali"), ("Orrin Pike", "lib-orrin")]
    assert entry["artistId"] == "lib-kali"
    only_one = {fold("Orrin Pike"): "lib-orrin"}
    entry = album_entry(
        single("Kali Fen & Orrin Pike"), library=only_one, names={A: "Kali Fen"}.get
    )
    assert people(entry) == [("Kali Fen", "sh.ar.demo.1"), ("Orrin Pike", "lib-orrin")]


def test_a_featured_credit_with_one_item_is_cut_where_the_item_s_name_is_known() -> None:
    names = {A: "Kali Fen"}.get
    entry = album_entry(single("Kali Fen feat. Orrin Pike"), names=names)
    assert people(entry) == [("Kali Fen", "sh.ar.demo.1"), ("Orrin Pike", "sh.ar.demo.a-al-1")]
    entry = album_entry(single("Kali Fen & Bo feat. Orrin Pike"), names=names)
    assert [name for name, _ in people(entry)] == ["Kali Fen", "Bo", "Orrin Pike"]
    # A duo the item names whole, featuring another: the duo stays one artist.
    entry = album_entry(single("Quill & Marrow feat. Bo"), names={A: "Quill & Marrow"}.get)
    assert people(entry) == [("Quill & Marrow", "sh.ar.demo.1"), ("Bo", "sh.ar.demo.a-al-1")]
    # Not known: one artist for the credit, as before.
    assert people(album_entry(single("Kali Fen feat. Orrin Pike"))) == [
        ("Kali Fen feat. Orrin Pike", "sh.ar.demo.1")
    ]


@pytest.mark.parametrize(
    ("credit", "name"),
    [
        ("Quill & Marrow", "Quill & Marrow"),  # the item is the whole credit: a duo
        ("Salt, Ash & Ember", "salt, ash & ember"),
        ("Tyler Quill, The Maker", "Tyler Quill, The Maker"),
        ("Salt, Ash & Ember", "Sol Fen"),  # the item's name is not in the credit
        ("Ashen Vale & Bell", "Ash"),  # only part of a name
        ("Salt, Ash & Ember", ""),
    ],
)
def test_a_band_stays_one_artist(credit: str, name: str) -> None:
    entry = album_entry(single(credit), names={A: name}.get)
    assert people(entry) == [(credit, "sh.ar.demo.1")]


def test_a_band_beside_the_item_s_artist_stays_whole() -> None:
    entry = album_entry(single("Kali Fen, Salt, Ash & Ember"), names={A: "Kali Fen"}.get)
    assert [name for name, _ in people(entry)] == ["Kali Fen", "Salt, Ash & Ember"]


def test_only_a_credit_with_one_item_is_cut() -> None:
    names = {A: "Kali Fen", B: "Orrin Pike"}.get
    # Two items for two names: paired, as before.
    entry = album_entry(single("Kali Fen & Orrin Pike", (A, B)), names=names)
    assert people(entry) == [("Kali Fen", "sh.ar.demo.1"), ("Orrin Pike", "sh.ar.demo.2")]
    # Names the catalog lists come first.
    listed = replace(single("Kali Fen & Orrin Pike"), artists=("Kali Fen & Orrin Pike",))
    assert people(album_entry(listed, names=names)) == [("Kali Fen & Orrin Pike", "sh.ar.demo.1")]


def test_a_song_s_artists_and_album_artists_are_cut_alike() -> None:
    names = {A: "Kali Fen"}.get
    library = {fold("Kali Fen"): "lib-kali"}
    song = CatalogTrack(SONG, "Devour", "Kali Fen & Orrin Pike", 180_000, album=ALBUM)
    entry = song_entry(song, single("Kali Fen & Orrin Pike"), library=library, names=names)
    # The song credited as its album: the album's item, the song's own reference for the other.
    assert people(entry) == [("Kali Fen", "lib-kali"), ("Orrin Pike", "sh.ar.demo.t-t1-1")]
    assert [(p["name"], p["id"]) for p in entry["albumArtists"]] == [
        ("Kali Fen", "lib-kali"),
        ("Orrin Pike", "sh.ar.demo.a-al-1"),
    ]
    assert (entry["displayArtist"], entry["displayAlbumArtist"]) == ("Kali Fen & Orrin Pike",) * 2
    own = CatalogTrack(SONG, "Devour", "Kali Fen & Orrin Pike", 180_000, artist_refs=(A,))
    assert [n for n, _ in people(song_entry(own, names=names))] == ["Kali Fen", "Orrin Pike"]
    child = album_child(single("Kali Fen & Orrin Pike"), library=library, names=names)
    assert child["artists"] == child["albumArtists"]
    assert [p["name"] for p in child["artists"]] == ["Kali Fen", "Orrin Pike"]
    assert child["displayArtist"] == "Kali Fen & Orrin Pike"


def test_a_cut_credit_is_the_same_in_json_and_xml() -> None:
    page = CatalogArtist(A, "Kali Fen")
    entry = artist_entry(page, [single("Kali Fen & Orrin Pike")], names=known_names(None, [page]))
    album = entry["album"][0]
    assert [p["name"] for p in album["artists"]] == ["Kali Fen", "Orrin Pike"]
    server = {"version": "1.16.1", "type": "navidrome", "serverVersion": "0.65.0 (test)",
              "openSubsonic": True}  # fmt: skip

    def call(fmt: str) -> RestCall:
        return RestCall.build("getArtist", "GET", b"/rest/getArtist", fmt.encode(), [], None)

    _, body = encoded(call("f=json"), "ok", {"artist": entry}, server)
    assert json.loads(body)["subsonic-response"]["artist"]["album"][0]["artists"] == [
        {"id": "sh.ar.demo.1", "name": "Kali Fen"},
        {"id": "sh.ar.demo.a-al-1", "name": "Orrin Pike"},
    ]
    _, xml = encoded(call(""), "ok", {"artist": entry}, server)
    text = xml.decode()
    assert (
        '<artists id="sh.ar.demo.1" name="Kali Fen"></artists>'
        '<artists id="sh.ar.demo.a-al-1" name="Orrin Pike"></artists>'
    ) in text
    assert 'displayArtist="Kali Fen &amp; Orrin Pike"' in text
    read = xmlform.load(xml)["subsonic-response"]["artist"]
    assert read["album"][0]["artists"] == album["artists"]


def test_the_names_of_artist_items_known_without_asking() -> None:
    shown = ShownArtists()
    shown.shown([CatalogArtist(B, "Orrin Pike")])
    names = known_names(shown, [CatalogArtist(A, "Kali Fen")])
    assert (names(A), names(B), names(CatalogRef("demo", "9"))) == ("Kali Fen", "Orrin Pike", None)
    assert known_names(None)(A) is None


def test_the_artist_a_discography_lists() -> None:
    def rel(ident: str, credit: str, *refs: CatalogRef) -> CatalogRelease:
        return CatalogRelease(CatalogRef("demo", ident), "T", credit, ReleaseKind.ALBUM, "2031",
                              artist_refs=refs)  # fmt: skip

    joined = rel("1", "Kali Fen & Orrin Pike", A)
    # Its releases credited with exactly the name tell; else the one item all carry.
    assert discography_artist("Kali Fen", [joined, rel("2", "KALI FEN", A)]) == CatalogArtist(
        A, "Kali Fen"
    )
    assert discography_artist("Kali Fen", [joined]) == CatalogArtist(A, "Kali Fen")
    assert discography_artist("Kali Fen", [joined, rel("3", "Bo & Kali Fen", B)]) is None
    assert discography_artist("Kali Fen", [joined, rel("4", "Kali Fen", B)]) == CatalogArtist(
        B, "Kali Fen"
    )
    assert discography_artist("Kali Fen", [rel("5", "Kali Fen & Bo", A, B)]) is None
    assert discography_artist("", [joined]) is None

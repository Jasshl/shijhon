"""A placeholder of a release with a declared open license carries its credit in the
file's tags - the copyright, license and comment fields - and so does the audio that
takes its place, in each format's own fields; a release without license data gets none."""

from __future__ import annotations

import shutil
from pathlib import Path

from mutagen.flac import FLAC
from mutagen.id3 import ID3
from mutagen.mp4 import MP4

from shijhon.catalog.model import CatalogRef, CatalogRelease, CatalogTrack, ReleaseKind
from shijhon.placeholders import tags as tagging
from shijhon.placeholders.silence import silent_flac
from tests.harness.library import tone

URL = "https://creativecommons.org/licenses/by-sa/4.0/"
SOURCE = "https://archive.org/details/an-invented-item"


def release(*, licensed: bool = True, compilation: bool = False) -> CatalogRelease:
    ref = CatalogRef("addonexample", "r1")
    artist = "Various Artists" if compilation else "Hollow Pines"
    tracks = tuple(
        CatalogTrack(
            CatalogRef("addonexample", f"r1t{n}"),
            f"Song {n}",
            f"Guest {n}" if compilation else artist,
            200_000,
            1,
            n,
            album=ref,
        )
        for n in (1, 2)
    )
    return CatalogRelease(
        ref,
        "Paper Lanterns",
        artist,
        ReleaseKind.COMPILATION if compilation else ReleaseKind.ALBUM,
        "2014-03-02",
        tracks,
        license="CC BY-SA 4.0" if licensed else None,
        license_url=URL if licensed else None,
        source_url=SOURCE if licensed else None,
    )


def test_a_placeholder_of_a_licensed_release_carries_its_credit() -> None:
    item = release()
    comments = tagging.placeholder_tags(tagging.catalog_album_tags(item), item.tracks[0], item)
    assert comments["copyright"] == [
        f"2014 Hollow Pines. Licensed to the public under {URL} verify at {SOURCE}"
    ]
    assert comments["license"] == [URL]
    assert comments["comment"] == [
        f'"Song 1" by Hollow Pines, CC BY-SA 4.0 ({URL}). Source: {SOURCE}'
    ]
    # ... beside the artist and title apps show.
    assert (comments["title"], comments["artist"]) == (["Song 1"], ["Hollow Pines"])


def test_each_song_of_a_compilation_carries_its_own_creator() -> None:
    item = release(compilation=True)
    second = tagging.placeholder_tags({}, item.tracks[1], item)
    assert second["copyright"][0].startswith("2014 Guest 2. Licensed to the public under")
    assert second["comment"][0].startswith('"Song 2" by Guest 2, CC BY-SA 4.0')


def test_a_release_without_license_data_gets_no_credit_tags() -> None:
    item = release(licensed=False)
    comments = tagging.placeholder_tags(tagging.catalog_album_tags(item), item.tracks[0], item)
    assert not {"copyright", "license", "comment"} & set(comments)
    # A license named without addresses: the name stands for them.
    named = CatalogRelease(
        item.ref, item.title, item.artist, item.kind, None, item.tracks, license="CC0 1.0"
    )
    tags = tagging.placeholder_tags({}, item.tracks[0], named)
    assert tags["license"] == ["CC0 1.0"]
    assert tags["copyright"] == ["Hollow Pines. Licensed to the public under CC0 1.0"]


def test_the_credit_is_written_into_the_file_and_into_audio_that_takes_its_place(
    tmp_path: Path,
) -> None:
    item = release()
    comments = tagging.placeholder_tags(tagging.catalog_album_tags(item), item.tracks[0], item)
    # The silent placeholder: Vorbis comments, as Navidrome reads them.
    placeholder = tmp_path / "placeholder.flac"
    placeholder.write_bytes(silent_flac(200))
    tagging.write_flac(placeholder, comments)
    written = FLAC(placeholder)
    assert written["copyright"] == comments["copyright"] and written["license"] == [URL]
    assert written["comment"] == comments["comment"]
    raw = tagging.raw_tags(placeholder)
    for name, aliases in tagging.CREDIT_TAGS.items():
        assert tagging.mapped(raw, aliases) == comments[name]
    # Delivered audio in place of it: each format's own fields.
    mp3 = tmp_path / "delivered.mp3"
    shutil.copyfile(tone(440, 1, "mp3"), mp3)
    tagging.write_delivered(mp3, comments)
    id3 = ID3(mp3)
    assert id3["TCOP"].text == comments["copyright"]
    assert id3.getall("COMM")[0].text == comments["comment"]
    assert id3["TXXX:LICENSE"].text == [URL] and id3["WCOP"].url == URL
    m4a = tmp_path / "delivered.m4a"
    shutil.copyfile(tone(440, 1, "m4a"), m4a)
    tagging.write_delivered(m4a, comments)
    mp4 = MP4(m4a)
    assert mp4["cprt"] == comments["copyright"] and mp4["\xa9cmt"] == comments["comment"]
    assert [bytes(v).decode() for v in mp4["----:com.apple.iTunes:LICENSE"]] == [URL]
    for path in (mp3, m4a):
        raw = tagging.raw_tags(path)
        for name, aliases in tagging.CREDIT_TAGS.items():
            assert tagging.mapped(raw, aliases) == comments[name], (path.suffix, name)
        # A recovery that rebuilds the placeholder from such a file keeps the credit.
        rebuilt = tagging.placeholder_comments_from(raw, {"title": "Song 1", "artist": "x"})
        assert {k: rebuilt[k] for k in ("copyright", "license", "comment")} == {
            k: comments[k] for k in ("copyright", "license", "comment")
        }


def test_a_release_without_license_data_writes_none_into_delivered_audio(
    tmp_path: Path,
) -> None:
    item = release(licensed=False)
    comments = tagging.placeholder_tags(tagging.catalog_album_tags(item), item.tracks[0], item)
    mp3 = tmp_path / "delivered.mp3"
    shutil.copyfile(tone(440, 1, "mp3"), mp3)
    tagging.write_delivered(mp3, comments)
    id3 = ID3(mp3)
    assert not id3.getall("TCOP") and not id3.getall("COMM") and not id3.getall("WCOP")
    assert not id3.getall("TXXX:LICENSE")


def test_an_international_license_address_is_written_where_id3_wants_ascii(
    tmp_path: Path,
) -> None:
    address = "https://例え.jp/许可"
    item = release()
    licensed = CatalogRelease(
        item.ref, item.title, item.artist, item.kind, "2014", item.tracks,
        license="CC BY 4.0", license_url=address, source_url="https://例え.jp/item/作品",
    )  # fmt: skip
    comments = tagging.placeholder_tags({}, item.tracks[0], licensed)
    mp3 = tmp_path / "delivered.mp3"
    shutil.copyfile(tone(440, 1, "mp3"), mp3)
    tagging.write_delivered(mp3, comments)  # (no UnicodeEncodeError)
    id3 = ID3(mp3)
    assert id3["WCOP"].url == "https://xn--r8jz45g.jp/%E8%AE%B8%E5%8F%AF"
    # The text fields keep the address as it was given.
    assert id3["TXXX:LICENSE"].text == [address]
    assert "verify at https://例え.jp/item/作品" in id3["TCOP"].text[0]


def test_the_credit_marker_carries_the_license_through_a_rebuild() -> None:
    item = release()
    comments = tagging.placeholder_tags({}, item.tracks[0], item)
    assert tagging.credit_of({k: v for k, v in comments.items()}) == {
        "license": "CC BY-SA 4.0",
        "license_url": URL,
        "source_url": SOURCE,
    }
    unlicensed = release(licensed=False)
    assert tagging.MARKER_CREDIT not in tagging.placeholder_tags(
        {}, unlicensed.tracks[0], unlicensed
    )
    assert (
        tagging.credit_of({}) == {}
        and tagging.credit_of({tagging.MARKER_CREDIT: ["not json"]}) == {}
    )
    assert tagging.credit_of({tagging.MARKER_CREDIT: ['{"license": 3}']}) == {}


def test_a_rebuilt_credit_keeps_only_proper_links() -> None:
    marker = (
        '{"license": "CC BY 4.0", "license_url": "javascript:alert(1)",'
        ' "source_url": "https://user:pw@example.invalid/x"}'
    )
    assert tagging.credit_of({tagging.MARKER_CREDIT: [marker]}) == {"license": "CC BY 4.0"}
    good = '{"license": "CC0 1.0", "license_url": "https://creativecommons.org/publicdomain/zero/1.0/"}'
    assert tagging.credit_of({tagging.MARKER_CREDIT: [good]})["license_url"].endswith("/1.0/")

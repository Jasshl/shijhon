"""Navidrome 0.65.0's album artist, as its album ID uses it (``matching/grouping.py``).

Measured with the pinned release: an artist tag "A, B" alone gives the album artist "A, B";
with an artists list [A, B] and no album artist tag, "A" (another album); with the album
artist tag "A, B" pinned, "A, B" again; a compilation stays "Various Artists"; an artist
tag of one value is split on " / ", " feat. ", "; " (and their like, in any letter case),
not on ", ", "&",
"x", "+", "with", "and", "/" or ";" without spaces; several album artist values, or an
album artists list alone, are joined with " • ". The acceptance tests of the artist lists
check the album IDs that follow from it (``test_artist_lists.py``).
"""

from __future__ import annotations

import pytest

from shijhon.matching.grouping import (
    DEFAULT_RULE,
    PREVIOUS_RULE,
    AlbumRule,
    album_artist,
    first_artist,
)

PREVIOUS = AlbumRule.parse(PREVIOUS_RULE)
DEFAULT = AlbumRule.parse(DEFAULT_RULE)


def album_key(tags: dict[str, list[str]], artist: str = "") -> tuple[str, ...]:
    return DEFAULT.key(tags, artist)


@pytest.mark.parametrize(
    ("artist", "artists", "first"),
    [
        (["Ash, Bell"], [], "Ash, Bell"),
        (["Ash, Bell"], ["Ash", "Bell"], "Ash"),
        (["Ash feat. Bell"], [], "Ash"),
        (["Ash / Bell"], [], "Ash"),
        (["Ash; Bell"], [], "Ash"),
        (["Ash ft Bell"], [], "Ash"),
        # In any letter case (measured: Navidrome splits "Feat.", "FT" as "feat.", "ft").
        (["Ash Feat. Bell"], [], "Ash"),
        (["Ash FEAT. Bell"], [], "Ash"),
        (["Ash FEAT Bell"], [], "Ash"),
        (["Ash Ft. Bell"], [], "Ash"),
        (["Ash FT Bell"], [], "Ash"),
        (["Ash Featuring Bell"], [], "Ash Featuring Bell"),
        (["Ash Feat. Bell / Cole"], [], "Ash"),
        # An empty first part is dropped (measured).
        (["; Bell"], [], "Bell"),
        (["; Ash; Bell"], [], "Ash"),
        (["Ash Feat. "], [], "Ash"),
        (["Ash/Bell"], [], "Ash/Bell"),
        (["Ash;Bell"], [], "Ash;Bell"),
        (["Ash & Bell"], [], "Ash & Bell"),
        (["Ash x Bell"], [], "Ash x Bell"),
        (["Ash", "Bell"], [], "Ash"),  # several values: not split
        ([], [], ""),
    ],
)
def test_the_first_track_artist_is_as_navidrome_reads_it(
    artist: list[str], artists: list[str], first: str
) -> None:
    assert first_artist(artist, artists) == first


def test_the_first_value_of_an_artists_list_is_the_album_artist_unsplit() -> None:
    # Measured: ARTISTS ["Ash / Bell", "Cora"] without an album artist tag shows the album
    # artist "Ash / Bell"; only an artist tag's one value is split.
    assert album_artist({}, first_artist(["Zed"], ["Ash / Bell", "Cora"])) == "Ash / Bell"
    assert album_artist({}, first_artist(["Ash Feat. Bell"])) == "Ash"


def test_an_artists_list_without_an_album_artist_tag_changes_the_album() -> None:
    tags = {"album": ["Night"]}
    joined = album_key(tags, first_artist(["Ash, Bell"]))
    assert album_key(tags, first_artist(["Ash, Bell"], ["Ash", "Bell"])) != joined
    pinned = {**tags, "albumartist": ["Ash, Bell"]}
    assert album_key(pinned, first_artist(["Ash, Bell"], ["Ash", "Bell"])) == joined


def test_a_compilation_keeps_various_artists_whatever_the_track_artists() -> None:
    tags = {"album": ["Night"], "compilation": ["1"]}
    assert album_artist(tags, first_artist(["Ash, Bell"], ["Ash", "Bell"])) == "Various Artists"


def test_album_artists_lists_are_joined_as_navidrome_shows_them() -> None:
    assert album_artist({"albumartist": ["Pale", "Quill"]}, "Cora") == "Pale • Quill"
    assert album_artist({"albumartists": ["Pale", "Quill"]}, "Cora") == "Pale • Quill"
    # The singular tag wins: an album artists list beside it leaves the album as it is.
    assert album_artist({"albumartist": ["Ash, Bell"], "albumartists": ["Ash", "Bell"]}) == (
        "Ash, Bell"
    )


def test_the_rule_reads_as_navidrome_reads_it() -> None:
    rule = AlbumRule.parse(" MusicBrainz_AlbumID | albumartistid , Album,albumversion ")
    assert rule.spec == DEFAULT_RULE
    assert not rule.by_folder and not rule.legacy
    assert AlbumRule.parse("folder|album").by_folder
    assert AlbumRule.parse("album_legacy").legacy


def test_the_new_default_leaves_the_release_date_out() -> None:
    tags = {"album": ["Quiet Engines"], "albumartist": ["Tide Paper"]}
    old = {**tags, "releasedate": ["2001"]}
    new = {**tags, "releasedate": ["2015"]}
    assert DEFAULT.key(old) == DEFAULT.key(new)
    assert PREVIOUS.key(old) != PREVIOUS.key(new)
    # Under either, the version and the MusicBrainz album ID tell albums apart.
    for rule in (DEFAULT, PREVIOUS):
        assert rule.key(old) != rule.key({**old, "albumversion": ["Clean"]})
        mbid = {**old, "musicbrainz_albumid": ["0F0E0D0C-0000-4000-8000-000000000001"]}
        assert rule.key(mbid) == ("mbid", "0f0e0d0c-0000-4000-8000-000000000001")
        assert rule.key(mbid) != rule.key(old)


def test_keys_under_0_64s_rule_are_as_recorded_before() -> None:
    """Imports reviewed before keep comparable keys (``target_key``)."""
    tags = {"album": ["Night \u2018Letters\u2019"], "albumartist": ["Ash"], "releasedate": ["2001"]}
    assert PREVIOUS.key(tags) == ("tags", "ash", "night 'letters'", "", "2001")


def test_a_field_with_no_value_gives_way_to_the_next() -> None:
    rule = AlbumRule.parse("catalognumber|album,releasedate")
    assert rule.key({"album": ["A"], "catalognumber": ["X-1"]}) == ("tags", "X-1")
    assert rule.key({"album": ["A"], "releasedate": ["2001"]}) == ("tags", "a", "2001")
    assert AlbumRule.parse("folder,album").key({"album": ["A"]}, folder="x/y") == (
        "tags",
        "x/y",
        "a",
    )

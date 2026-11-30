"""An add-on's license fields (``license``, ``licenseUrl``, ``sourceUrl`` in the
full-catalog extension): read only as a name and links, and no part of what identifies a
release."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace

from shijhon.catalog.addon import Space, read_album, read_release
from shijhon.catalog.model import credit, release_data
from shijhon.fill.fills import _release_identity
from shijhon.playlists.service import release_fingerprint


def test_an_add_on_s_license_fields_are_read_only_as_names_and_links() -> None:
    full = Space("addonexample", "example.service", full=True)
    item = {
        "id": "a1",
        "title": "Open Album",
        "artist": "Someone",
        "license": "CC BY 4.0",
        "licenseUrl": "https://creativecommons.org/licenses/by/4.0/",
        "sourceUrl": "https://music.example.invalid/albums/a1",
    }
    read = read_release(full, item)
    assert read is not None
    assert (read.license, read.license_url, read.source_url) == (
        "CC BY 4.0",
        "https://creativecommons.org/licenses/by/4.0/",
        "https://music.example.invalid/albums/a1",
    )
    # Without the full-catalog extension the fields are not read.
    plain = read_release(Space("addonexample", "example.service"), item)
    assert plain is not None and (plain.license, plain.license_url, plain.source_url) == (
        None,
        None,
        None,
    )
    # A link is an http(s) address, or nothing: never a script, a user name or markup.
    for bad in (
        "javascript:alert(1)",
        "data:text/html,x",
        "ftp://example.invalid/a",
        "https://user:secret@example.invalid/",
        'https://example.invalid/"><script>',
        "https://example.invalid/a b",
        "https://" + "a" * 2000,
        "//example.invalid/",
        17,
        ["https://example.invalid/"],
    ):
        hostile = read_release(full, {**item, "licenseUrl": bad, "sourceUrl": bad})
        assert hostile is not None and (hostile.license_url, hostile.source_url) == (None, None)
    long = read_release(full, {**item, "license": "L" * 500})
    assert long is not None and long.license == "L" * 80
    assert credit(plain) is None
    unlinked = read_release(full, {"id": "a1", "title": "Open Album", "license": "CC0 1.0"})
    assert unlinked is not None and credit(unlinked) == '"Open Album", CC0 1.0'


def test_a_release_s_credit_is_no_part_of_what_identifies_it() -> None:
    """Saved fingerprints of releases (playlist previews, approved editions) are of their
    contents: the same before and after releases could carry a license."""
    space = Space("addonexample", "example.service", full=True)
    answer = {
        "id": "a1",
        "title": "Open Album",
        "artist": "Someone",
        "license": "CC BY 4.0",
        "licenseUrl": "https://creativecommons.org/licenses/by/4.0/",
        "sourceUrl": "https://music.example.invalid/albums/a1",
        "tracks": [
            {"id": f"t{n}", "title": f"Song {n}", "durationMs": 200_000, "discNumber": 1,
             "trackNumber": n}
            for n in (1, 2)
        ],
    }  # fmt: skip
    with_license = read_album(space, "a1", answer)
    without = replace(with_license, license=None, license_url=None, source_url=None)
    assert with_license.license and with_license != without
    assert release_fingerprint(with_license) == release_fingerprint(without)
    assert _release_identity(with_license) == _release_identity(without)
    # ... and exactly what it was computed from before the fields existed.
    data = release_data(without)
    for name in ("license", "license_url", "source_url", "artwork_template"):
        data.pop(name)
    for song in data["tracks"]:
        song.pop("artwork_template")
    expected = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    assert release_fingerprint(without) == expected

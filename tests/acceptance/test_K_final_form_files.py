"""Suite K (continued) — a song in final form, one file at a time.

What the reviews reproduced, each as it reaches an app: an answer passed on as the add-on
sent it after its tag was read past, an add-on whose answers do not all name their file,
two files of one add-on track and a link renewed, an earlier file while a play goes on and
after it went into the library, a file named by an app whatever range it asks for,
conditions before the range, an add-on that gives less than was asked, and what a keep
checks before it writes.
"""

from __future__ import annotations

import io
import shutil
import struct
import time
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import anyio
import httpx
import pytest
from mutagen.id3 import ID3, TIT2
from mutagen.mp4 import MP4, MP4Cover

from shijhon.delivery import finalform, formed
from shijhon.delivery.dash import Dash
from shijhon.delivery.download_first import track_of
from shijhon.delivery.pacing import Limits
from shijhon.delivery.plays import PlayFile
from tests.acceptance.test_K_final_form_http import (
    APP,
    keeps,
    kept,
    let_go,
    row,
    song_of,
    stream,
)
from tests.conftest import NavidromeFactory
from tests.harness.audio_forms import audio_form
from tests.harness.dash_fixtures import dash_audio
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.fake_addon import FakeAddon, FakeTrack
from tests.harness.library import frequency_for


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[DeliveryWorld]:
    with delivery_world(
        navidrome_factory(), tmp_path_factory.mktemp("final-files"), keep_streamed_audio=True
    ) as w:
        yield w


@pytest.fixture
def a(world: DeliveryWorld) -> Iterator[FakeAddon]:
    world.clear_sources()
    addon = world.addon("A")
    world.add_source(addon)
    yield addon
    world.clear_sources()
    keeps(world, True)
    world.services.deliverer.settings.dash_start = "at_once"


def full_row(world: DeliveryWorld, song: str) -> Any:
    found = world.server.call(
        lambda: world.services.store.fetchone(
            "SELECT * FROM placeholders WHERE song_id = ?", [song]
        )
    )
    assert found is not None
    return found


def expire_link(world: DeliveryWorld) -> Any:
    """The songs' links expire now; what restores the setting."""
    settings = world.services.deliverer.settings
    ttl = settings.pin_ttl_seconds
    settings.pin_ttl_seconds = 0.0

    def restore() -> None:
        settings.pin_ttl_seconds = ttl

    return restore


# --- an answer passed on as the add-on sent it ---------------------------------------------


def test_raw_aac_behind_a_tag_of_its_own_is_sent_whole(world: DeliveryWorld, a: FakeAddon) -> None:
    """Raw ADTS AAC with an ID3 tag before it is no file Shijhon writes tags into; finding
    that out means reading past the tag. The app still gets the file from its first byte:
    as long as it was told, tag and all."""
    keeps(world, False)
    song, fakes, raw = song_of(world, [a], "files-adts-id3", "adts", seconds=8)
    held = io.BytesIO()
    tag = ID3()
    tag.add(TIT2(encoding=3, text=["A title"]))
    tag.save(held, padding=lambda info: 48000)
    source = held.getvalue() + raw
    fakes[a].audio.write_bytes(source)
    answer = stream(world, song)
    assert answer.status_code == 200 and answer.content == source
    assert answer.headers["content-length"] == str(len(source))
    again = stream(world, song, {"range": "bytes=0-"}, client="second")
    assert again.status_code == 206 and again.content == source


# --- an add-on whose answers do not all name their file --------------------------------------


def test_a_first_part_without_a_tag_and_a_later_part_with_one_are_never_joined(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """The add-on answers the file's first part without an entity tag, and later ranges
    with one - of another version of the same size, as it turns out. A seek gets one
    file's bytes: the request is begun again by the tag, and when the first part still
    names no file, it is answered from one answer of the add-on's alone, read from the
    file's start. No tag of Shijhon's is made for it."""
    keeps(world, False)
    key = "files-mixed-tags"
    song, fakes, source = song_of(world, [a], key, "mp3_plain", seconds=30)
    other = world.tmp / f"{key}-other.mp3"
    shutil.copyfile(audio_form("mp3_plain", frequency_for(key) + 110, 30), other)
    assert other.stat().st_size == len(source) and other.read_bytes() != source
    fakes[a].etag_from = 200_000
    fakes[a].later_audio, fakes[a].later_etag = other, '"revision-b"'
    expected = world.final_form(song, source)
    theirs = world.final_form(song, other.read_bytes())
    first = len(expected) - 5000
    seek = stream(world, song, {"range": f"bytes={first}-{first + 500}"})
    assert seek.status_code == 206 and "etag" not in seek.headers
    assert seek.content == expected[first : first + 501]
    assert seek.content != theirs[first : first + 501]
    assert seek.headers["content-range"] == f"bytes {first}-{first + 500}/{len(expected)}"


def test_an_add_on_that_names_its_file_only_on_later_ranges_gets_a_tag_once_shown(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """The same file throughout, its first part answered without an entity tag and later
    ranges with one: begun again by that tag, the request cannot be shown to be of one
    file (the first part still says none), and is answered from one answer - the right
    bytes, without a tag of Shijhon's."""
    keeps(world, False)
    song, fakes, source = song_of(world, [a], "files-late-tag", "flac_pad", seconds=20)
    fakes[a].etag_from = 150_000
    expected = world.final_form(song, source)
    middle = len(expected) * 2 // 3
    seek = stream(world, song, {"range": f"bytes={middle}-"})
    assert seek.status_code == 206 and seek.content == expected[middle:]
    assert "etag" not in seek.headers


# --- two files of one add-on track -----------------------------------------------------------


@pytest.mark.parametrize("moving", [True, False], ids=["another-path", "another-query"])
def test_two_files_of_one_track_never_share_a_tag_or_a_play(
    world: DeliveryWorld, a: FakeAddon, moving: bool
) -> None:
    """One add-on track, two links that give two files - other audio of one size, each
    under the same entity tag of the add-on's (which the add-on protocol does not allow:
    one track's strong tag names the same bytes whatever link gives them). Every renewed
    link's first bytes are read before a play goes on with it - whether its path changed
    or only its query -, and these show another file: the outputs have tags of their own,
    and a play that began on the first is not joined to the second."""
    keeps(world, False)
    key = f"files-two-resources-{'path' if moving else 'query'}"
    song, fakes, source = song_of(world, [a], key, "mp3_plain", seconds=20, path_per_link=moving)
    expected = world.final_form(song, source)
    middle = len(expected) // 2
    first = stream(world, song, {"range": f"bytes=0-{middle - 1}"})
    tag = first.headers["etag"]
    assert first.status_code == 206 and first.content == expected[:middle]
    other = world.tmp / f"{key}-other.mp3"
    shutil.copyfile(audio_form("mp3_plain", frequency_for(key) + 110, 20), other)
    theirs = world.final_form(song, other.read_bytes())
    assert other.stat().st_size == len(source) and theirs != expected
    let_go(world)
    restore = expire_link(world)
    fakes[a].audio = other  # (its next link points to another file, with the same tag)
    try:
        bare = stream(world, song, {"range": f"bytes={middle}-"})
        assert bare.content not in (theirs[middle:], expected[middle:])  # (no audio at all)
        ranged = stream(world, song, {"range": f"bytes={middle}-", "if-range": tag})
        assert ranged.status_code == 200 and ranged.content == theirs
        assert ranged.headers["etag"] not in (tag, None)
        fresh = stream(world, song, client="another-app")
        assert fresh.content == theirs and fresh.headers["etag"] != tag
    finally:
        restore()


@pytest.mark.parametrize("moving", [True, False], ids=["another-path", "another-query"])
def test_a_renewed_link_to_the_same_file_goes_on_with_the_play(
    world: DeliveryWorld, a: FakeAddon, moving: bool
) -> None:
    """A renewed link - another path, or another query - is the play's file when its
    add-on's track, its size and its strong entity tag are the play's, and its first
    bytes are too: read once for every new link, beside the request for the audio. The
    play goes on under the tag it began with."""
    keeps(world, False)
    key = f"files-same-elsewhere-{'path' if moving else 'query'}"
    song, _, source = song_of(world, [a], key, "flac_pad", seconds=20, path_per_link=moving)
    expected = world.final_form(song, source)
    middle = len(expected) // 2
    first = stream(world, song, {"range": f"bytes=0-{middle - 1}"})
    tag = first.headers["etag"]
    let_go(world)
    restore = expire_link(world)
    a.clear()
    try:
        rest = stream(world, song, {"range": f"bytes={middle}-", "if-range": tag})
    finally:
        restore()
    assert rest.status_code == 206 and rest.content == expected[middle:]
    assert rest.headers["etag"] == tag and len(a.requests("stream")) == 1
    # The new link's first part was read (its file is shown to be the play's), and its
    # audio asked for beside it: nothing after them.
    asked = [r["range"] for r in a.requests("audio")]
    assert asked[0] == f"bytes=0-{formed.HEAD_FETCH - 1}" and len(asked) == 2, asked
    # Its next range needs no first part again: the link is known.
    a.clear()
    more = stream(world, song, {"range": f"bytes={middle + 100}-{middle + 199}", "if-range": tag})
    assert more.status_code == 206 and more.content == expected[middle + 100 : middle + 200]
    assert [r["range"] for r in a.requests("audio")] != [f"bytes=0-{formed.HEAD_FETCH - 1}"]


def test_a_link_signed_anew_is_the_same_file_after_a_restart(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """After a restart the same file at the add-on - its track, its size, its strong
    entity tag, its first bytes - and the same tags give the same file again, under the
    same tag: whether its link is signed in its query or has a path of its own each
    time. Where a link points is no part of what the file is."""
    nd, tmp = navidrome_factory(), tmp_path_factory.mktemp("files-restart")
    addon = FakeAddon("A")
    addon.start()
    try:
        with delivery_world(nd, tmp) as before:
            before.add_source(addon)
            signed, _, one = song_of(before, [addon], "files-restart-signed", "mp3_id3", 10)
            moving, _, two = song_of(
                before, [addon], "files-restart-moving", "mp3_id3", 10, path_per_link=True
            )
            first = {
                song: stream(before, song, {"range": "bytes=0-9999"}) for song in (signed, moving)
            }
            expected = {
                signed: before.final_form(signed, one),
                moving: before.final_form(moving, two),
            }
        with delivery_world(nd, tmp) as after:
            same = stream(
                after, signed, {"range": "bytes=10000-", "if-range": first[signed].headers["etag"]}
            )
            assert same.status_code == 206 and same.content == expected[signed][10000:]
            assert same.headers["etag"] == first[signed].headers["etag"]
            other = stream(
                after, moving, {"range": "bytes=10000-", "if-range": first[moving].headers["etag"]}
            )
            assert other.status_code == 206 and other.content == expected[moving][10000:]
            assert other.headers["etag"] == first[moving].headers["etag"]
    finally:
        addon.stop()


# --- an earlier file, and the library's --------------------------------------------------------


def test_a_play_that_goes_on_is_answered_by_its_own_file_also_when_it_has_it(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """A listener holds part of a song; a download puts another file in the library. The
    play's next request names its file with ``If-None-Match``: "not modified", from that
    file - never a range of the library's file at the play's offsets."""
    keeps(world, False)
    song, _, source = song_of(world, [a], "files-active-304", "flac_pad", seconds=20)
    expected = world.final_form(song, source)
    first = stream(world, song, {"range": "bytes=0-39999"})
    tag = first.headers["etag"]
    assert world.client(client="downloader").request("download", {"id": song}).status_code == 200
    copy = kept(world, song).read_bytes()
    assert len(copy) != len(expected)
    named = {"range": "bytes=40000-40999", "if-none-match": tag}
    unchanged = stream(world, song, named)
    assert unchanged.status_code == 304 and unchanged.headers["etag"] == tag
    assert unchanged.content == b""
    # ... and its bytes for the range it asks for next, the play still on its file.
    ranged = stream(world, song, {"range": "bytes=40000-40999", "if-range": tag})
    assert ranged.status_code == 206 and ranged.content == expected[40000:41000]
    bare = stream(world, song, {"range": "bytes=41000-41999"})
    assert bare.status_code == 206 and bare.content == expected[41000:42000]
    # A condition that names another file is the library's to answer.
    stale = stream(world, song, {"range": "bytes=42000-42999", "if-match": '"stale"'})
    assert stale.status_code == 412


def test_the_last_bytes_of_an_earlier_file_named_by_another_listener(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """Shijhon holds a song's earlier file whole; a download put another one in the
    library. A listener it knows no play of asks for the file's last bytes by its tag:
    resolved over that file's size, and answered from it."""
    keeps(world, False)
    song, _, source = song_of(world, [a], "files-named-suffix", "flac_pad", seconds=10)
    expected = world.final_form(song, source)
    whole = stream(world, song)
    tag = whole.headers["etag"]
    assert whole.content == expected
    assert world.client(client="downloader").request("download", {"id": song}).status_code == 200
    copy = kept(world, song).read_bytes()
    assert copy[-500:] != expected[-500:] or len(copy) != len(expected)
    a.clear()
    last = stream(world, song, {"range": "bytes=-500", "if-range": tag}, client="new-listener")
    assert last.status_code == 206 and last.content == expected[-500:]
    total = len(expected)
    assert last.headers["content-range"] == f"bytes {total - 500}-{total - 1}/{total}"
    assert last.headers["etag"] == tag and a.requests() == []


def test_a_kept_song_stays_navidrome_s_when_its_file_is_put_in_place_anew(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """A song kept exactly as it was served; its tags are then corrected by a copy that
    takes the file's place (another inode). The file its plays were sent is no earlier
    file to be served again: an app that names its tag gets Navidrome's answers, the file
    as it is now."""
    song, _, source = song_of(world, [a], "files-atomic-edit", "mp3_plain", seconds=12)
    expected = world.final_form(song, source)
    first = stream(world, song)
    tag = first.headers["etag"]
    path = kept(world, song)
    assert path.read_bytes() == expected
    staged = path.with_suffix(".tmp")
    shutil.copyfile(path, staged)
    tags = ID3(staged)
    tags.add(TIT2(encoding=3, text=["New title after promotion"]))
    tags.save(staged, padding=lambda info: info.padding)
    staged.replace(path)
    now = path.read_bytes()
    assert len(now) == len(expected) and now != expected
    a.clear()
    for number, condition in enumerate(("if-none-match", "if-range", "if-match")):
        answer = stream(
            world, song, {"range": "bytes=0-4095", condition: tag}, client=f"fresh-{number}"
        )
        assert "etag" not in answer.headers  # (Navidrome's)
        if condition == "if-match":
            assert answer.status_code == 412
        elif condition == "if-range":
            assert answer.status_code == 200 and answer.content == now
        else:
            assert answer.status_code == 206 and answer.content == now[:4096]
    assert a.requests() == []


def test_a_kept_song_named_among_other_tags_after_a_restart_asks_no_add_on(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """After a restart Shijhon holds nothing of a kept song. A request that lists the tag
    Shijhon gave it beside another one is Navidrome's, like one that names it alone: no
    add-on is asked for a file Shijhon made."""
    nd, tmp = navidrome_factory(), tmp_path_factory.mktemp("files-mixed-list")
    addon = FakeAddon("A")
    addon.start()
    try:
        songs: dict[str, tuple[str, bytes, str]] = {}
        with delivery_world(nd, tmp, keep_streamed_audio=True) as before:
            before.add_source(addon)
            for form in ("flac_pad", "mp3_plain"):
                key = f"files-mixed-list-{form.replace('_', '-')}"
                song, _, _ = song_of(before, [addon], key, form, seconds=8)
                answer = stream(before, song)
                assert kept(before, song).read_bytes() == answer.content
                songs[form] = (song, answer.content, answer.headers["etag"])
        with delivery_world(nd, tmp, keep_streamed_audio=True) as after:
            for song, content, tag in songs.values():
                addon.clear()
                listed = f'{tag}, "other"'
                matched = stream(after, song, {"range": "bytes=8000-8001", "if-match": listed})
                assert matched.status_code == 412
                none = stream(after, song, {"range": "bytes=8000-8001", "if-none-match": listed})
                assert none.status_code == 206 and none.content == content[8000:8002]
                ranged = stream(after, song, {"range": "bytes=8000-8001", "if-range": tag})
                assert ranged.status_code == 200 and ranged.content == content
                assert addon.requests("audio") == [] and addon.requests("stream") == []
    finally:
        addon.stop()


# --- conditions before the range ---------------------------------------------------------------


@pytest.mark.parametrize("form", ["mp3_id3", "wav"])
def test_a_range_that_cannot_be_met_is_told_so_only_after_the_conditions(
    world: DeliveryWorld, a: FakeAddon, form: str
) -> None:
    """A range past the file's end: "not satisfiable" is the answer to a request without
    conditions. One that names the file gets "not modified", one whose ``If-Match`` names
    another gets its refusal, and one whose ``If-Range`` does gets the whole file."""
    keeps(world, False)
    song, _, source = song_of(world, [a], f"files-past-end-{form}", form, seconds=8)
    expected = world.final_form(song, source) if form != "wav" else source
    tag = stream(world, song, {"range": "bytes=0-1"}).headers["etag"]
    past = {"range": "bytes=9999999-"}
    for method in ("GET", "HEAD"):
        plain = stream(world, song, past, method=method)
        assert plain.status_code == 416
        assert plain.headers["content-range"] == f"bytes */{len(expected)}"
        unchanged = stream(world, song, {**past, "if-none-match": tag}, method=method)
        assert unchanged.status_code == 304 and unchanged.headers["etag"] == tag
        assert (
            stream(world, song, {**past, "if-match": '"stale"'}, method=method).status_code == 412
        )
        whole = stream(world, song, {**past, "if-range": '"stale"'}, method=method)
        assert whole.status_code == 200 and whole.headers["content-length"] == str(len(expected))
        assert whole.content == (expected if method == "GET" else b"")
        named = stream(world, song, {**past, "if-range": tag}, method=method)
        assert named.status_code == 416  # (the file it names: its range, which is not there)


def test_a_post_that_names_the_file_it_has_is_refused(world: DeliveryWorld, a: FakeAddon) -> None:
    """ "Not modified" is an answer to GET and HEAD; for any other method a matching
    ``If-None-Match`` is a failed precondition."""
    keeps(world, False)
    song, _, source = song_of(world, [a], "files-post", "mp3_plain", seconds=5)
    expected = world.final_form(song, source)
    tag = stream(world, song, {"range": "bytes=0-1"}).headers["etag"]
    assert stream(world, song, method="POST").content == expected
    for named in (tag, "*"):
        assert stream(world, song, {"if-none-match": named}, method="POST").status_code == 412
        assert stream(world, song, {"if-none-match": named}).status_code == 304
    assert stream(world, song, {"if-none-match": '"other"'}, method="POST").content == expected


# --- the add-on's limits, its short answers, and songs warmed ahead ---------------------------


def test_a_first_seek_with_one_opening_at_the_add_on_waits_for_nothing_of_its_own(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """The add-on allows one audio opening at a time, and the request is no play (a later
    range of a song nobody plays): the file's first part has the opening, the span beside
    it is not asked for - it never waits for one, nor holds one the plan needs - and the
    seek is answered by one request after the other."""
    keeps(world, False)
    song, _, source = song_of(world, [a], "files-one-opening", "flac_pad", seconds=30)
    expected = world.final_form(song, source)
    middle = len(expected) // 2
    stream(world, song, method="HEAD", client="probe")  # (its link, found before)
    world.server.call(_forget_plans(world))
    pace = next(
        s.pace for s in world.server.call(world.services.sources.enabled) if s.name == a.name
    )
    assert pace is not None
    before = pace.limits
    pace.configure(Limits(0.0, 4, 1))
    a.clear()
    try:
        began = time.monotonic()
        seek = stream(world, song, {"range": f"bytes={middle}-"})
        took = time.monotonic() - began
    finally:
        pace.configure(before)
    assert seek.status_code == 206 and seek.content == expected[middle:]
    assert took < 5.0 and pace._opening == 0
    asked = [r["range"] for r in a.requests("audio")]
    assert asked[0] == "bytes=0-131071" and len(asked) == 2, asked


def _forget_plans(world: DeliveryWorld) -> Any:
    async def forget() -> None:
        world.services.deliverer._plans.clear()

    return forget


@pytest.mark.parametrize("form", ["flac_pad", "mp3_id3", "m4a_aac_end"])
def test_an_add_on_that_sends_less_than_was_asked_still_gives_the_range_asked_for(
    world: DeliveryWorld, a: FakeAddon, form: str
) -> None:
    """An origin that answers a range with a shorter one, and says so: the app gets the
    range it asked for all the same - Shijhon asks the add-on for what is missing, piece
    after piece, by the file's tag. (An app does not ask for the rest of a range it was
    promised less of: some players stop there.)"""
    keeps(world, False)
    key = f"files-short-ranges-{form.replace('_', '-')}"
    song, fakes, source = song_of(world, [a], key, form, seconds=30)
    fakes[a].range_cap = 50_000
    expected = world.final_form(song, source)
    total, at = len(expected), len(expected) // 2
    part = stream(world, song, {"range": f"bytes={at}-"})
    assert part.status_code == 206 and part.content == expected[at:]
    assert part.headers["content-range"] == f"bytes {at}-{total - 1}/{total}"
    assert part.headers["content-length"] == str(total - at)
    asked = a.requests("audio")
    assert len(asked) >= (total - at) // 50_000
    # (Each piece that follows another by the file's own tag: all but the file's first
    # part and the audio asked for beside it.)
    assert all(r["if_match"] for r in asked[2:])
    bounded = stream(world, song, {"range": f"bytes={at}-{at + 119_999}"}, client="bounded")
    assert bounded.status_code == 206 and bounded.content == expected[at : at + 120_000]
    # The whole file, from its start, and as a range from byte zero.
    whole = stream(world, song, client="whole")
    assert whole.status_code == 200 and whole.content == expected
    ranged = stream(world, song, {"range": "bytes=0-"}, client="ranged")
    assert ranged.status_code == 206 and ranged.content == expected


def test_an_add_on_whose_partial_answers_contradict_themselves_is_not_passed_on(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """A partial answer whose Content-Length is not what its Content-Range covers is no
    answer to promise anything by: the request fails before its headers, as any broken
    answer's does - never a range that ends early."""
    keeps(world, False)
    song, fakes, source = song_of(world, [a], "files-torn-ranges", "mp3_id3", seconds=20)
    expected = world.final_form(song, source)
    first = stream(world, song, {"range": "bytes=0-999"})
    assert first.status_code == 206 and first.content == expected[:1000]
    fakes[a].range_length_extra = 7
    let_go(world)
    middle = len(expected) // 2
    torn = stream(world, song, {"range": f"bytes={middle}-"}, client="torn")
    assert torn.status_code != 206 and torn.content != expected[middle:]
    assert torn.headers.get("content-type", "").startswith(("application/json", "text/xml"))


@pytest.mark.parametrize("form", ["mp3_id3", "m4a_aac_end"])
def test_a_song_warmed_ahead_is_planned_and_its_first_seek_asks_once(
    world: DeliveryWorld, a: FakeAddon, form: str
) -> None:
    """Warm-ahead's own request reads the plan off its answer: a seek into the song before
    anything of it was played costs the add-on one request, as one into a song under way.
    An M4A's index after its audio is read while the song is warmed, so neither its
    play nor a seek to the file's end waits for it."""
    keeps(world, False)
    key = f"files-warmed-{form.replace('_', '-')}"
    song, _, source = song_of(world, [a], key, form, seconds=30)
    expected = world.final_form(song, source)
    track = track_of(full_row(world, song))
    assert world.server.call(lambda: world.services.deliverer.prewarm(track))
    assert len(a.requests("audio")) == (2 if form == "m4a_aac_end" else 1)
    a.clear()
    middle = len(expected) // 2
    seek = stream(world, song, {"range": f"bytes={middle}-"})
    assert seek.status_code == 206 and seek.content == expected[middle:]
    assert len(a.requests("audio")) == 1 and a.requests("stream") == []


@pytest.mark.parametrize("form", ["mp3", "flac", "m4a"])
def test_a_first_seek_past_a_large_cover_of_the_file_s_own(
    world: DeliveryWorld, a: FakeAddon, form: str
) -> None:
    """The add-on's file has a cover of 300 KiB before its audio, which the song's file
    does not carry. A first seek gets the right bytes of the file without it: the first
    part tells the cover's size, and the audio is asked for from that much further on,
    beside what the plan itself still needs - the cover itself is not read, in an M4A's
    index either. The file's first probe and its play from the start agree."""
    keeps(world, False)
    key = f"files-cover-{form}"
    plain_form = {"mp3": "mp3_plain", "flac": "flac_pad", "m4a": "m4a_aac_fast"}[form]
    song, fakes, plain = song_of(world, [a], key, plain_form, seconds=30)
    cover = bytes(range(256)) * 1200
    if form == "mp3":
        size = len(cover)
        header = b"ID3\x04\x00\x00" + bytes(
            [(size >> 21) & 0x7F, (size >> 14) & 0x7F, (size >> 7) & 0x7F, size & 0x7F]
        )
        source = header + cover + plain
        fakes[a].audio.write_bytes(source)
    elif form == "flac":
        picture = bytes([6]) + len(cover).to_bytes(3, "big") + cover
        source = plain[:42] + picture + plain[42:]
        fakes[a].audio.write_bytes(source)
    else:
        tagged = MP4(fakes[a].audio)
        tagged["covr"] = [MP4Cover(cover, imageformat=MP4Cover.FORMAT_JPEG)]
        tagged.save()
        source = fakes[a].audio.read_bytes()
        assert source.index(b"mdat") > 300_000  # (its index, cover and all, comes first)
    expected = world.final_form(song, source)
    assert len(expected) < len(source) - 250_000
    middle = len(expected) * 2 // 3
    fakes[a].chunk_delay = 0.05  # (16 KiB each 50 ms: reading the cover would take a second)
    began = time.monotonic()
    seek = stream(world, song, {"range": f"bytes={middle}-{middle + 999}"}, client="seek")
    took = time.monotonic() - began
    assert seek.status_code == 206 and seek.content == expected[middle : middle + 1000]
    assert took < 0.8, took
    fakes[a].chunk_delay = 0.0
    a.clear()
    let_go(world)
    world.server.call(_forget_plans(world))
    seek = stream(world, song, {"range": f"bytes={middle}-"})
    assert seek.status_code == 206 and seek.content == expected[middle:]
    assert seek.headers["content-range"] == f"bytes {middle}-{len(expected) - 1}/{len(expected)}"
    asked = a.requests("audio")
    assert len(asked) <= 4, [r["range"] for r in asked]
    probe = stream(world, song, method="HEAD", client="probe")
    assert probe.headers["content-length"] == str(len(expected))
    assert stream(world, song, client="whole").content == expected


# --- one plan for one file --------------------------------------------------------------------


def test_one_request_makes_a_file_s_plan_and_the_next_takes_over_when_it_leaves(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """Requests that need a file's plan at once: one makes it and the others wait for it;
    when that one leaves without a decision, the next makes it. A plan made for one tag
    is never another tag's, whatever their sizes."""
    song, _, source = song_of(world, [a], "files-election", "flac_pad", seconds=5)
    stream(world, song, method="HEAD")
    deliverer = world.services.deliverer
    pin = deliverer.pinned(song)
    assert pin is not None
    form = formed.Form(finalform.Recipe('{"title": ["Election"]}'))
    plan = finalform.run(
        finalform.planning(len(source), form.recipe), lambda at, size: source[at : at + size]
    )

    async def scenario() -> tuple[list[str], list[Any]]:
        made: list[str] = []
        release = anyio.Event()
        results: list[Any] = []

        async def slow() -> finalform.Plan | None:
            made.append("first")
            await release.wait()
            return plan

        async def quick() -> finalform.Plan | None:
            made.append("second")
            return plan

        async with anyio.create_task_group() as group:
            scope = anyio.CancelScope()

            async def leaves() -> None:
                with scope:
                    await deliverer._decided(pin, form, len(source), '"a"', slow)

            async def waits() -> None:
                results.append(await deliverer._decided(pin, form, len(source), '"a"', quick))

            group.start_soon(leaves)
            await anyio.sleep(0.02)
            group.start_soon(waits)
            group.start_soon(waits)
            await anyio.sleep(0.02)
            assert made == ["first"]  # (the others wait for it)
            scope.cancel()  # (it leaves without a decision: the next one makes it)
        other = await deliverer._decided(pin, form, len(source), '"b"', quick)
        results.append(other)
        return made, results

    made, results = world.server.call(scenario)
    assert made == ["first", "second", "second"]  # (once for tag "a" after all, once for "b")
    assert results[0] is results[1] is plan


# --- what a keep checks ------------------------------------------------------------------------


@pytest.mark.parametrize("when", ["before the second look", "before the swap"])
def test_a_keep_never_puts_a_song_s_audio_under_another_song_s_row(
    world: DeliveryWorld, a: FakeAddon, when: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A song's audio was streamed whole; while its keep waits for the song's turn, its
    ID becomes another catalog song's placeholder. The audio is that of the track it was
    fetched for - told to the keep, and checked against the row under the swap's own lock
    - and does not go in."""
    keeps(world, False)
    key = f"files-keep-{when.split()[-1]}"
    song, _, source = song_of(world, [a], key, "flac_pad", seconds=5)
    expected = world.final_form(song, source)
    assert stream(world, song).content == expected
    track = track_of(full_row(world, song))
    download_first = world.services.download_first
    engine = world.services.engine
    store = world.services.store
    path = download_first.work_dir / f".{key}.part"

    async def becomes_another() -> None:
        other = "demo:9990001" + ("1" if when == "before the swap" else "2")
        await store.execute(
            "UPDATE placeholders SET track_ref = ? WHERE song_id = ?", [other, song]
        )

    if when == "before the second look":
        settled = download_first.settled

        async def later(song_id: str) -> Any:
            await becomes_another()
            return await settled(song_id)

        monkeypatch.setattr(download_first, "settled", later)
    else:
        replace_with = engine.replace_with_delivered

        async def swapped(*args: Any, **kwargs: Any) -> Any:
            await becomes_another()
            return await replace_with(*args, **kwargs)

        monkeypatch.setattr(engine, "replace_with_delivered", swapped)

    async def keep() -> str | None:
        download_first.work_dir.mkdir(parents=True, exist_ok=True)
        path.write_bytes(expected)
        return await download_first.keep_streamed(track, path, None)

    failure = world.server.call(keep)
    assert failure == "another catalog song now has its ID"
    assert row(world, song)["state"] == "placeholder"


# --- joined DASH files -------------------------------------------------------------------------

SECONDS = 6


@pytest.fixture
def dash(world: DeliveryWorld) -> Iterator[Dash]:
    joiner = world.services.deliverer.dash
    assert joiner is not None
    world.services.deliverer.settings.dash_start = "complete"
    yield joiner
    world.services.deliverer.settings.dash_start = "at_once"


def dash_song(world: DeliveryWorld, key: str, a: FakeAddon) -> str:
    song, _, _ = world.placeholder_track(key, [], seconds=SECONDS)
    folder = dash_audio(key, SECONDS, "timeline", 1, "flac")
    a.add(FakeTrack(isrc=str(full_row(world, song)["isrc"]), audio=folder / "out.mpd", dash=folder))
    return song


async def read(opened: Any) -> bytes:
    data = bytearray()
    try:
        if opened.body is not None:
            async for chunk in opened.body:
                data += chunk
    finally:
        await opened.close()
    return bytes(data)


def test_a_play_on_a_joined_file_without_tags_keeps_it_when_another_gets_one_with(
    world: DeliveryWorld, a: FakeAddon, dash: Dash
) -> None:
    """A play began on a joined file as it is (a catalog song before it was in the
    library has no tags to write). A later play of the song is sent the file with its
    tags - a copy; the first one's file stays, and its next range is of that very file,
    by its tag."""
    keeps(world, False)
    song = dash_song(world, "files-dash-raw-play", a)
    track = track_of(full_row(world, song))
    plain = replace(track, tags=None, placeholder=None)
    deliverer = world.services.deliverer

    async def scenario() -> tuple[bytes, str, bytes, str, bytes, str]:
        first = await deliverer.open(plain, "bytes=0-999")
        raw_tag = dict(first.headers)[b"etag"].decode()
        play = PlayFile(first.pin, None, None)
        start = await read(first)
        tagged = await deliverer.open(track, None)
        new_tag = dict(tagged.headers)[b"etag"].decode()
        whole = await read(tagged)
        later = await deliverer.open(plain, "bytes=1000-1999", play=play)
        assert later.status == 206
        return (
            start,
            raw_tag,
            whole,
            new_tag,
            await read(later),
            dict(later.headers)[b"etag"].decode(),
        )

    start, raw_tag, whole, new_tag, rest, rest_tag = world.server.call(scenario)
    # (Both are native files Shijhon wrote of the segments, the first without tags.)
    assert new_tag.startswith('"sf-') and raw_tag.startswith('"sf-') and new_tag != raw_tag
    assert rest_tag == raw_tag and whole[:2000] != start + rest
    files = [joined for joined in dash._files.values() if joined.etag in (raw_tag, new_tag)]
    assert len(files) == 2  # (both kept: each play's own)
    raw = next(joined for joined in files if joined.etag == raw_tag)
    assert raw.path.read_bytes()[:2000] == start + rest


def test_a_joined_file_past_the_size_goes_when_its_time_is_up_without_a_request(
    world: DeliveryWorld, a: FakeAddon, dash: Dash, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file just joined stays a few seconds for the requests that waited for it, also
    past the size the files may take; when that time is up it goes - looked at again then,
    whether or not a request comes."""
    keeps(world, False)
    monkeypatch.setattr("shijhon.delivery.dash.FRESH_SECONDS", 3.0)
    limit = dash.max_bytes
    known = set(dash._files)
    dash.max_bytes = 1
    try:
        for key in ("files-dash-size-1", "files-dash-size-2"):
            assert stream(world, dash_song(world, key, a)).status_code == 200
        assert len(set(dash._files) - known) == 2  # (both just kept: neither goes yet)
        deadline = time.monotonic() + 8
        while len(set(dash._files) - known) > 1:
            assert time.monotonic() < deadline, "the size was not looked at again"
            time.sleep(0.1)
        assert dash._reserved == 0 and not dash._leaving
    finally:
        dash.max_bytes = limit


def test_conditions_on_a_joined_file_come_before_its_range(
    world: DeliveryWorld, a: FakeAddon, dash: Dash
) -> None:
    keeps(world, False)
    song = dash_song(world, "files-dash-past-end", a)
    whole = stream(world, song)
    tag = whole.headers["etag"]
    past = {"range": "bytes=99999999-"}
    assert stream(world, song, past).status_code == 416
    assert stream(world, song, {**past, "if-none-match": tag}).status_code == 304
    assert stream(world, song, {**past, "if-match": '"stale"'}).status_code == 412
    again = stream(world, song, {**past, "if-range": '"stale"'})
    assert again.status_code == 200 and again.content == whole.content


# --- a file an app names, whatever range it asks for ----------------------------------------


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_a_file_an_app_names_answers_by_its_name_whatever_range_is_asked_for(
    world: DeliveryWorld, a: FakeAddon, method: str
) -> None:
    """Shijhon holds a song's earlier file whole; a download put another, longer one in
    the library. A listener it knows no play of names the earlier file: that file is
    chosen by its name, for a GET and for a HEAD - its conditions are evaluated against
    it, and then its range against its own size. A range past its end is "not modified"
    or that file's own refusal, never bytes of the library's copy at those offsets."""
    keeps(world, False)
    key = f"files-named-any-range-{method.lower()}"
    song, _, source = song_of(world, [a], key, "flac_pad", seconds=20)
    expected = world.final_form(song, source)
    whole = stream(world, song)
    tag, total = whole.headers["etag"], len(expected)
    assert whole.content == expected
    assert world.client(client="downloader").request("download", {"id": song}).status_code == 200
    library = kept(world, song).read_bytes()
    assert len(library) > total + 3  # (the range past the earlier file's end is in it)
    a.clear()
    count = iter(range(100))

    def ask(headers: dict[str, str]) -> httpx.Response:
        return stream(world, song, headers, method=method, client=f"named-{next(count)}")

    inside, past = {"range": "bytes=12345-12347"}, {"range": f"bytes={total}-{total + 2}"}
    body = expected[12345:12348] if method == "GET" else b""
    for where in (inside, past):
        unchanged = ask({**where, "if-none-match": tag})
        assert unchanged.status_code == 304 and unchanged.headers["etag"] == tag
        assert unchanged.content == b""
    for name in ("if-range", "if-match"):
        ranged = ask({**inside, name: tag})
        assert ranged.status_code == 206 and ranged.content == body
        assert ranged.headers["content-range"] == f"bytes 12345-12347/{total}"
        assert ranged.headers["etag"] == tag
        refused = ask({**past, name: tag})
        assert refused.status_code == 416 and refused.content == b""
        assert refused.headers["content-range"] == f"bytes */{total}"
        assert refused.headers["etag"] == tag
    assert a.requests() == []
    if method == "HEAD":
        # A HEAD is no play: the same listener's next range, which names nothing, is
        # the library's.
        probe = {"range": "bytes=100-199", "if-range": tag}
        assert stream(world, song, probe, method="HEAD", client="prober").status_code == 206
        later = stream(world, song, {"range": "bytes=100-199"}, client="prober")
        assert later.status_code == 206 and later.content == library[100:200]


def test_a_weak_tag_of_shijhons_among_a_requests_tags_asks_no_add_on(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """After a restart Shijhon holds nothing of a kept song. A request whose conditions
    list the tag Shijhon gave it as a weak one, beside another, speaks of a file Shijhon
    made: it is Navidrome's, with all its conditions, and no add-on is asked for it - as
    for one that names the tag as a strong one."""
    nd, tmp = navidrome_factory(), tmp_path_factory.mktemp("files-weak-list")
    addon = FakeAddon("A")
    addon.start()
    try:
        songs: dict[str, tuple[str, bytes, str]] = {}
        with delivery_world(nd, tmp, keep_streamed_audio=True) as before:
            before.add_source(addon)
            for form in ("flac_pad", "mp3_plain"):
                key = f"files-weak-list-{form.replace('_', '-')}"
                song, _, _ = song_of(before, [addon], key, form, seconds=8)
                answer = stream(before, song)
                assert kept(before, song).read_bytes() == answer.content
                songs[form] = (song, answer.content, answer.headers["etag"])
        with delivery_world(nd, tmp, keep_streamed_audio=True) as after:
            for song, content, tag in songs.values():
                addon.clear()
                listed = f'W/{tag}, "other"'
                matched = stream(after, song, {"range": "bytes=8000-8001", "if-match": listed})
                assert matched.status_code == 412
                none = stream(after, song, {"range": "bytes=8000-8001", "if-none-match": listed})
                assert none.status_code == 206 and none.content == content[8000:8002]
                assert addon.requests("audio") == [] and addon.requests("stream") == []
    finally:
        addon.stop()


# --- a file's layout, for as long as its link is ---------------------------------------------


@pytest.mark.parametrize("evicted", [False, True], ids=["plan-kept", "plan-gone"])
def test_a_flac_file_planned_before_its_size_was_told_keeps_its_layout(
    world: DeliveryWorld, a: FakeAddon, evicted: bool
) -> None:
    """A FLAC file whose whole answer tells no size is planned without it, and its
    padding chosen then. Its size turns out to give the output the silent placeholder's
    size - which a plan made with the size avoids, by one byte of padding more. The play
    goes on in the layout it began in, also when the plan itself is gone by then (room
    was needed for others) and is made again: the same bytes at the same offsets, for
    the play and for a new listener."""
    keeps(world, False)
    key = f"files-unsized-layout-{'gone' if evicted else 'kept'}"
    song, fakes, source = song_of(world, [a], key, "flac_pad", seconds=20)
    deliverer = world.services.deliverer
    known = world.final_form(song, source)
    before = deliverer.silent_size
    deliverer.silent_size = lambda path: len(known)  # (what the unsized plan's output has)
    try:
        fakes[a].untold_size = True
        first = stream(world, song)
        assert first.status_code == 200 and len(first.content) == len(known)
        assert first.content == known
        let_go(world)
        if evicted:
            world.server.call(_forget_plans(world))
        fakes[a].untold_size = False
        middle = len(known) // 2
        for client in (APP, "a-new-listener"):
            part = stream(world, song, {"range": f"bytes={middle}-{middle + 4095}"}, client=client)
            assert part.status_code == 206, (client, part.content[:200])
            assert part.content == known[middle : middle + 4096], client
            assert part.headers["content-range"] == f"bytes {middle}-{middle + 4095}/{len(known)}"
    finally:
        deliverer.silent_size = before


# --- an index after the audio that takes no tags ---------------------------------------------


def test_an_m4a_whose_last_index_takes_no_tags_is_one_file_for_every_request(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """An M4A that plays, whose index after the audio Shijhon does not write into (it
    says fragments may follow). A range before the index is answered without reading it;
    the first answer that has bytes of it reads it before its headers, and what the file
    is - the source's own last part, padded to the size stated - is the same for every
    request, under one tag. It is kept as any delivery is: tagged then, not as served."""
    key = "files-rear-unwritable"
    song, fakes, plain = song_of(world, [a], key, "m4a_aac_end", seconds=20)
    start = plain.index(b"moov", len(plain) // 2) - 4
    trex = struct.pack(">I4s", 32, b"trex") + bytes(4) + struct.pack(">IIIII", 1, 1, 0, 0, 0)
    mvex = struct.pack(">I4s", 8 + len(trex), b"mvex") + trex
    size = len(plain) - start + len(mvex)
    source = plain[:start] + struct.pack(">I", size) + plain[start + 4 :] + mvex
    fakes[a].audio.write_bytes(source)
    expected = world.final_form(song, source)
    total = len(expected)
    assert total > len(source) and expected[: len(source)] == source
    keeps(world, False)
    early = stream(world, song, {"range": "bytes=1000-1999"}, client="early")
    assert early.status_code == 206 and early.content == expected[1000:2000]
    assert early.headers["content-range"] == f"bytes 1000-1999/{total}"
    tag = early.headers["etag"]
    assert not any(str(r["range"]).startswith(f"bytes={start}-") for r in a.requests("audio"))
    end = stream(world, song, {"range": f"bytes={start - 10}-", "if-range": tag}, client="end")
    assert end.status_code == 206 and end.content == expected[start - 10 :]
    assert end.headers["etag"] == tag
    keeps(world, True)
    whole = stream(world, song)
    assert whole.status_code == 200 and whole.content == expected
    assert whole.headers["etag"] == tag
    path = kept(world, song)
    library = path.read_bytes()
    assert library != expected  # (not kept as served: its tags were written for the keep)
    assert (MP4(path).tags or {})["©nam"] == [f"Title {key} Song 1"]


# --- a file without a tag of the add-on's ---------------------------------------------------


def test_a_file_without_a_tag_is_one_file_for_its_own_link_alone(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """An add-on that names its audio by no entity tag: two answers of one link that
    tell the same size are one file (nothing else can be told of them), and its output
    never gets a tag of Shijhon's. Another link is that file only by its size and its
    first bytes: one that gives other audio of the same size does not go on with the
    play, and what was planned for the first link maps none of its ranges."""
    keeps(world, False)
    key = "files-tagless-links"
    song, fakes, source = song_of(world, [a], key, "mp3_plain", seconds=20, etag=False)
    expected = world.final_form(song, source)
    middle = len(expected) // 2
    first = stream(world, song, {"range": f"bytes=0-{middle - 1}"})
    assert first.status_code == 206 and first.content == expected[:middle]
    assert "etag" not in first.headers
    more = stream(world, song, {"range": f"bytes={middle}-{middle + 999}"})
    assert more.status_code == 206 and more.content == expected[middle : middle + 1000]
    assert "etag" not in more.headers
    other = world.tmp / f"{key}-other.mp3"
    shutil.copyfile(audio_form("mp3_plain", frequency_for(key) + 110, 20), other)
    theirs = world.final_form(song, other.read_bytes())
    assert other.stat().st_size == len(source) and theirs != expected
    let_go(world)
    restore = expire_link(world)
    fakes[a].audio = other
    try:
        bare = stream(world, song, {"range": f"bytes={middle + 1000}-"})
        assert bare.content not in (theirs[middle + 1000 :], expected[middle + 1000 :])
        fresh = stream(world, song, client="another-app")
        assert fresh.status_code == 200 and fresh.content == theirs
        assert "etag" not in fresh.headers
    finally:
        restore()


# --- the add-on's own tag, byte for byte ------------------------------------------------------


def raw_stream(
    world: DeliveryWorld, song: str, headers: list[tuple[bytes, bytes]]
) -> httpx.Response:
    """A stream request whose headers are sent as the bytes given."""
    client = world.client()
    items = [*client.auth_params(), ("f", "json"), ("id", song)]
    url = f"{client.base_url}/rest/stream"
    return client.http.send(client.http.build_request("GET", url, params=items, headers=headers))


def test_an_add_on_s_tag_with_a_byte_beyond_ascii_is_passed_on_as_it_is(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """An entity tag may hold bytes beyond ASCII (RFC 9110, 8.8.3). A file served as it
    is carries the add-on's own tag: passed on byte for byte, matched when the app names
    it again, and sent back to the add-on the same way for the play's later ranges."""
    keeps(world, False)
    song, fakes, source = song_of(world, [a], "files-tag-bytes", "wav", seconds=3)
    fakes[a].etag_value = '"caf\xe9-1"'
    tag = b'"caf\xe9-1"'
    first = raw_stream(world, song, [(b"range", b"bytes=0-999")])
    assert first.status_code == 206 and first.content == source[:1000]
    assert [v for k, v in first.headers.raw if k.lower() == b"etag"] == [tag]
    unchanged = raw_stream(world, song, [(b"range", b"bytes=1000-1999"), (b"if-none-match", tag)])
    assert unchanged.status_code == 304
    ranged = [(b"range", b"bytes=1000-1999"), (b"if-range", tag)]
    rest = raw_stream(world, song, ranged)
    assert rest.status_code == 206 and rest.content == source[1000:2000]
    let_go(world)
    a.clear()
    again = raw_stream(world, song, ranged)
    assert again.status_code == 206 and again.content == source[1000:2000]
    assert [r["if_match"] for r in a.requests("audio")] == ['"caf\xe9-1"']


# --- the first part's own answer ---------------------------------------------------------------


def test_a_seek_the_first_part_holds_waits_for_no_other_answer(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """A first request for a small range near the file's start: the file's first part,
    asked for the plan, holds it. The answer asked for beside it is not waited for - also
    when its headers are slow to come."""
    keeps(world, False)
    song, _, source = song_of(world, [a], "files-head-covers", "mp3_plain", seconds=20)
    expected = world.final_form(song, source)

    async def slow_beside() -> Any:
        async def slow(response: httpx.Response) -> None:
            span = response.request.headers.get("range", "")
            if span.startswith("bytes=") and not span.startswith("bytes=0-"):
                await anyio.sleep(1.0)

        client = (await world.services.sources.enabled())[0].http
        client.event_hooks["response"].append(slow)
        return client, slow

    client, hook = world.server.call(slow_beside)
    try:
        began = time.monotonic()
        seek = stream(world, song, {"range": "bytes=60000-60500"})
        took = time.monotonic() - began
    finally:
        client.event_hooks["response"].remove(hook)
    assert seek.status_code == 206 and seek.content == expected[60000:60501]
    assert took < 0.7, took


# --- a link that answers no more ---------------------------------------------------------------


@pytest.mark.parametrize("capped", [False, True], ids=["whole-ranges", "capped-ranges"])
def test_a_link_that_gives_one_answer_is_renewed_for_the_rest(
    world: DeliveryWorld, a: FakeAddon, capped: bool
) -> None:
    """Every link of the add-on's gives one answer: after the play's own link expired, a
    seek's new link gives the file's first part (read to show it is the play's file),
    and then answers no more. The link is renewed and the rest asked for by the file's
    strong ETag - before the headers, and after them for each piece of an add-on that
    gives ranges in parts of its own size (slowly): the app gets the whole range it was
    promised, with or without a condition, never a body cut short or an error."""
    keeps(world, False)
    key = f"files-one-answer-{'capped' if capped else 'whole'}"
    song, fakes, source = song_of(world, [a], key, "mp3_plain", seconds=30)
    expected = world.final_form(song, source)
    first = stream(world, song, {"range": "bytes=0-999"})
    tag = first.headers["etag"]
    assert first.content == expected[:1000]
    fakes[a].expire_after = 1
    if capped:
        fakes[a].range_cap, fakes[a].chunk_delay = 115_000, 0.008
    restore = expire_link(world)
    try:
        for headers in ({"range": "bytes=32000-"}, {"range": "bytes=32000-", "if-range": tag}):
            let_go(world)
            a.clear()
            answer = stream(world, song, headers)
            assert answer.status_code == 206 and answer.content == expected[32000:]
            assert answer.headers["etag"] == tag
            links = {r["generation"] for r in a.requests("audio")}
            assert len(links) >= (4 if capped else 2)  # (a new link for what was missing)
            assert all(
                r["if_match"] == r0
                for r in a.requests("audio")[1:]
                for r0 in [a.requests("audio")[1]["if_match"]]
            )
    finally:
        restore()


def test_a_tagless_m4a_whose_audio_differs_behind_a_gap_is_not_continued(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """A front-index M4A with 8 KiB of other boxes between its index and its audio, from
    an add-on that names its audio by no tag. A renewed link gives a file of the same
    size and the same index whose first audio differs: the play does not go on with it -
    its first audio bytes, which tell the file, are read where its first chunk is, not
    right after the index."""
    from tests.unit.test_finalform import box, index_of, rebuilt

    keeps(world, False)
    key = "files-m4a-gap"
    song, fakes, plain = song_of(world, [a], key, "m4a_aac_fast", seconds=20, etag=False)
    gap = box(b"free", bytes(8192))
    shifted = rebuilt(plain, lambda kind, payload: None, len(gap))
    _, end = index_of(shifted)
    source = shifted[:end] + gap + shifted[end:]
    mdat = source.index(b"mdat", end) - 4
    fakes[a].audio.write_bytes(source)
    other = bytearray(source)
    other[mdat + 8 + 744] ^= 0x01
    alternate = world.tmp / f"{key}-other.m4a"
    alternate.write_bytes(bytes(other))
    expected = world.final_form(song, source)
    theirs = world.final_form(song, bytes(other))
    at = next(i for i, (x, y) in enumerate(zip(expected, theirs, strict=True)) if x != y)
    first = stream(world, song, {"range": "bytes=0-8191"})
    assert first.status_code == 206 and first.content == expected[:8192]
    let_go(world)
    restore = expire_link(world)
    fakes[a].audio = alternate
    try:
        later = stream(world, song, {"range": f"bytes={at}-{at + 1023}"})
        assert later.content != theirs[at : at + 1024]
        assert later.status_code != 206
    finally:
        restore()


def test_a_torn_first_answer_is_refused_before_any_header(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """The add-on's partial answers say more in their Content-Length than their
    Content-Range covers. A first request from the file's start is refused before any
    header of audio - never the add-on's own bytes, nor more than was asked for (the
    plan's larger request). Once the add-on answers soundly, the same app's requests
    all get one file, its final form, from its start and further on."""
    keeps(world, False)
    song, fakes, source = song_of(world, [a], "files-torn-start", "mp3_plain", seconds=30)
    expected = world.final_form(song, source)
    fakes[a].range_length_extra = 7
    refused = stream(world, song, {"range": "bytes=0-79999"})
    assert refused.status_code != 206 and "content-range" not in refused.headers
    assert source[:1000] not in refused.content
    fakes[a].range_length_extra = 0
    let_go(world)
    later = stream(world, song, {"range": "bytes=80000-129999"})
    start = stream(world, song, {"range": "bytes=0-129999"})
    assert later.content == expected[80000:130000] and start.content == expected[:130000]
    total = f"/{len(expected)}"
    assert later.headers["content-range"].endswith(total)
    assert start.headers["content-range"].endswith(total)


def test_a_flac_play_keeps_its_padding_on_a_renewed_link(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """A FLAC file whose plan chose one byte more of padding (its output would have had
    the silent placeholder's size): a play of it whose link is renewed goes on in that
    layout - its seeks get its bytes, with or without a condition. A play that began on
    a link whose plan was made without the file's size goes on in its own layout beside
    it, on the same renewed link."""
    keeps(world, False)
    song, fakes, source = song_of(world, [a], "files-padding-renewed", "flac_pad", seconds=20)
    deliverer = world.services.deliverer
    plain = world.final_form(song, source)
    before = deliverer.silent_size
    deliverer.silent_size = lambda path: len(plain)
    restore = lambda: None  # noqa: E731
    try:
        bumped = stream(world, song, client="whole").content
        assert len(bumped) == len(plain) + 1
        first = stream(world, song, {"range": "bytes=0-8191"})
        tag = first.headers["etag"]
        assert first.content == bumped[:8192]
        let_go(world)
        restore = expire_link(world)
        for headers in (
            {"range": "bytes=80000-81999"},
            {"range": "bytes=80000-81999", "if-range": tag},
        ):
            let_go(world)
            seek = stream(world, song, headers)
            assert seek.status_code == 206 and seek.content == bumped[80000:82000]
            assert seek.headers["etag"] == tag
        restore()
        # A play begun without the size, and a new listener's on the renewed link.
        song, fakes, source = song_of(world, [a], "files-padding-two", "flac_pad", seconds=20)
        plain = world.final_form(song, source)
        deliverer.silent_size = lambda path: len(plain)
        fakes[a].untold_size = True
        assert stream(world, song).content == plain
        fakes[a].untold_size = False
        let_go(world)
        restore = expire_link(world)
        fresh = stream(world, song, {"range": "bytes=0-999"}, client="fresh")
        assert fresh.headers["content-range"].endswith(f"/{len(plain) + 1}")
        restore()
        restore = lambda: None  # noqa: E731
        let_go(world)
        mine = stream(world, song, {"range": "bytes=100000-104095"})
        assert mine.status_code == 206 and mine.content == plain[100000:104096]
        theirs = stream(world, song, {"range": "bytes=100000-104095"}, client="fresh")
        assert theirs.status_code == 206 and theirs.content == plain[99999:104095]
    finally:
        restore()
        deliverer.silent_size = before


def test_an_m4a_s_chapters_are_served_and_kept(world: DeliveryWorld, a: FakeAddon) -> None:
    """An M4A with a chapter list in its index's user data: the file served and the file
    kept exactly as served both have it, as Mutagen and FFmpeg read it, and the same
    audio."""
    from tests.harness.audio_forms import decoded
    from tests.unit.test_finalform import box, chapter_box, chapters_of, rebuilt

    keeps(world, True)
    song, fakes, plain = song_of(world, [a], "files-m4a-chapters", "m4a_aac_fast", seconds=20)
    chapters = chapter_box(world.tmp)

    def add(kind: bytes, payload: bytes) -> bytes | None:
        return box(kind, payload + chapters) if kind == b"udta" else None

    source = rebuilt(plain, add, len(chapters))
    fakes[a].audio.write_bytes(source)
    served = stream(world, song)
    assert served.status_code == 200 and served.content == world.final_form(song, source)
    path = kept(world, song)
    assert path.read_bytes() == served.content
    assert chapters_of(path) == (["Intro"], "Intro")
    assert decoded(path) == decoded(
        audio_form("m4a_aac_fast", frequency_for("files-m4a-chapters"), 20)
    )


def test_a_cold_seek_given_up_gives_its_openings_back(world: DeliveryWorld, a: FakeAddon) -> None:
    """A first seek into a song with a tag of its own: the file's first part is asked
    for, the audio beside it, and - the audio's place lying further on than that spare
    answer - the place itself beside reading on. Neither of the last two sends a byte; the
    app leaves and the request's time runs out: every answer is closed and every opening
    at the add-on given back."""
    keeps(world, False)
    key = "files-cold-given-up"
    song, fakes, plain = song_of(world, [a], key, "mp3_plain", seconds=30)
    size = 62_000  # (passed over by less than a race's distance: no spare asked for again)
    tag = b"ID3\x04\x00\x00" + bytes(
        [(size >> 21) & 0x7F, (size >> 14) & 0x7F, (size >> 7) & 0x7F, size & 0x7F]
    )
    source = tag + bytes(range(256)) * (size // 256) + bytes(size % 256) + plain
    fakes[a].audio.write_bytes(source)
    fakes[a].body_delay, fakes[a].body_delay_from = 12.0, formed.HEAD_FETCH
    expected = world.final_form(song, source)
    middle = len(expected) // 2

    client = world.client(client="leaving")
    params = [*client.auth_params(), ("id", song)]
    try:
        with pytest.raises(httpx.TimeoutException):
            httpx.get(
                f"{client.base_url}/rest/stream", params=params,
                headers={"range": f"bytes={middle}-"}, timeout=1.0,
            )  # fmt: skip
        later = [r for r in a.requests("audio") if not str(r["range"]).startswith("bytes=0-")]
        assert len(later) >= 2  # (the spare answer, and the place itself beside it)

        async def pace() -> Any:  # (the add-on's limits, as its link has them)
            pin = world.services.deliverer.pinned(song)
            assert pin is not None
            return pin.source.pace

        paced = world.server.call(pace)
        # (Within the request's own time, long before either answer would send a byte.)
        deadline = time.monotonic() + 7
        while world.server.call(lambda: _opening(paced)) and time.monotonic() < deadline:
            time.sleep(0.2)
        assert world.server.call(lambda: _opening(paced)) == 0
    finally:
        fakes[a].body_delay = 0.0


async def _opening(pace: Any) -> int:
    return int(pace._opening)

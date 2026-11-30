"""Suite K (continued) — a song in final form as HTTP has it, and across its files.

A file Shijhon serves has one entity tag, and a request's conditions are answered against
it the same way wherever the answer comes from (``delivery/conditions.py``). A song kept
exactly as it was served is the library's from then on - Navidrome answers for it, also
for a request that still names Shijhon's tag, also after a restart - and an earlier file is
served only as the safety net: to a play that began on it, or an app that names it, when
the library's file is another one. Two files at two add-ons never share a tag.
"""

from __future__ import annotations

import dataclasses
import shutil
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest

from shijhon.delivery import finalform
from tests.conftest import NavidromeFactory
from tests.harness.audio_forms import audio_form
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.engine import catalog_release
from tests.harness.fake_addon import FakeAddon, FakeTrack
from tests.harness.library import frequency_for

TYPES = {
    "mp3": "audio/mpeg", "flac": "audio/flac", "m4a": "audio/mp4", "wav": "audio/wav",
    "aac": "audio/aac",
}  # fmt: skip
APP = "web-player"


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[DeliveryWorld]:
    with delivery_world(
        navidrome_factory(), tmp_path_factory.mktemp("final-http"), keep_streamed_audio=True
    ) as w:
        yield w


@pytest.fixture
def a(world: DeliveryWorld) -> Iterator[FakeAddon]:
    world.clear_sources()
    addon = world.addon("A")
    world.add_source(addon)
    yield addon
    world.clear_sources()
    retention = world.services.deliverer.retention
    assert retention is not None
    retention.enabled = True


def song_of(
    world: DeliveryWorld,
    addons: list[FakeAddon],
    key: str,
    form: str,
    seconds: int = 3,
    **track: object,
) -> tuple[str, dict[FakeAddon, FakeTrack], bytes]:
    """A placeholder whose add-ons have a tone in the layout ``form``."""
    song, fakes, _ = world.placeholder_track(key, addons, seconds=seconds, **track)
    source = audio_form(form, frequency_for(key), seconds)
    audio = world.tmp / f"{key}{source.suffix}"
    shutil.copyfile(source, audio)
    for fake in fakes.values():
        fake.audio = audio
        fake.content_type = TYPES[source.suffix[1:]]
    return song, fakes, audio.read_bytes()


def stream(
    world: DeliveryWorld,
    song: str,
    headers: dict[str, str] | None = None,
    *,
    method: str = "GET",
    client: str = APP,
    **params: object,
) -> httpx.Response:
    return world.client(client=client).request(
        "stream", {"id": song, **params}, headers=headers, http_method=method
    )


def row(world: DeliveryWorld, song: str) -> dict[str, Any]:
    found = world.server.call(
        lambda: world.services.store.fetchone(
            "SELECT state, path, tags FROM placeholders WHERE song_id = ?", [song]
        )
    )
    assert found is not None
    return dict(found)


def kept(world: DeliveryWorld, song: str, timeout: float = 20.0) -> Path:
    """Until the song's audio is in the library: its file."""
    deadline = time.monotonic() + timeout
    while (found := row(world, song))["state"] != "delivered":
        assert time.monotonic() < deadline, "the streamed audio was not kept"
        time.sleep(0.1)
    return world.services.engine.layout.absolute(str(found["path"]))


def keeps(world: DeliveryWorld, on: bool) -> None:
    retention = world.services.deliverer.retention
    assert retention is not None
    retention.enabled = on


def let_go(world: DeliveryWorld) -> None:
    """Shijhon holds no file of any play any more (as when their room was needed)."""
    retention = world.services.deliverer.retention
    assert retention is not None

    async def drop() -> None:
        for entry in list(retention._entries.values()):
            retention._drop(entry, "dropped by the test")

    world.server.call(drop)


# --- a request's conditions ---------------------------------------------------------------


def matrix(ask: Any, expected: bytes, tag: str, middle: int) -> None:
    """Every answer of one file answers a request's conditions the same way, in HTTP's
    order: ``ask(headers, method)``."""
    total = len(expected)
    later = {"range": f"bytes={middle}-{middle + 1}"}
    rest = {"range": f"bytes={middle}-"}
    start = {"range": "bytes=0-99"}

    def whole(answer: httpx.Response) -> None:
        assert answer.status_code == 200 and answer.content == expected, answer.status_code
        assert "content-range" not in answer.headers and answer.headers["etag"] == tag

    def part(answer: httpx.Response, first: int, last: int) -> None:
        assert answer.status_code == 206 and answer.content == expected[first : last + 1]
        assert answer.headers["content-range"] == f"bytes {first}-{last}/{total}"
        assert answer.headers["etag"] == tag

    def unchanged(answer: httpx.Response) -> None:
        assert answer.status_code == 304 and answer.content == b""
        assert answer.headers["etag"] == tag

    # If-Match: the file named, or none of it - at its start, for a probe, anywhere.
    for headers in ({}, start, later):
        assert ask({**headers, "if-match": '"stale"'}).status_code == 412
        assert ask({**headers, "if-match": '"stale"'}, "HEAD").status_code == 412
        assert ask({**headers, "if-match": f"W/{tag}"}).status_code == 412  # (never weak)
    whole(ask({"if-match": tag}))
    whole(ask({"if-match": "*"}))
    part(ask({**start, "if-match": f'"stale", {tag}'}), 0, 99)
    part(ask({**later, "if-match": tag}), middle, middle + 1)
    # If-None-Match: the app has this file - also by a weak comparison, and "any".
    for headers in ({}, start, later, rest):
        unchanged(ask({**headers, "if-none-match": tag}))
        unchanged(ask({**headers, "if-none-match": f'"other", W/{tag}'}))
        unchanged(ask({**headers, "if-none-match": "*"}))
    head = ask({"if-none-match": tag}, "HEAD")
    assert head.status_code == 304 and head.headers["etag"] == tag
    # One that names another file changes nothing: the range asked for.
    part(ask({**later, "if-none-match": '"other"'}), middle, middle + 1)
    whole(ask({"if-none-match": '"other"'}))
    # If-Match comes first.
    assert ask({**later, "if-match": '"stale"', "if-none-match": tag}).status_code == 412
    unchanged(ask({**later, "if-match": tag, "if-none-match": tag}))
    # If-Range: this file's range, or the whole file - never a refusal.
    part(ask({**later, "if-range": tag}), middle, middle + 1)
    part(ask({**rest, "if-range": tag}), middle, total - 1)
    whole(ask({**later, "if-range": '"stale"'}))
    whole(ask({**later, "if-range": f"W/{tag}"}))
    whole(ask({**later, "if-range": "Wed, 21 Oct 2015 07:28:00 GMT"}))
    whole(ask({**start, "if-range": '"stale"'}))
    head = ask({**later, "if-range": '"stale"'}, "HEAD")
    assert head.status_code == 200 and head.headers["content-length"] == str(total)
    whole(ask({"if-range": '"stale"'}))  # (without a range it says nothing)
    # A date speaks of a file with a date: these have none, and it is passed over.
    part(ask({**later, "if-unmodified-since": "Wed, 21 Oct 2015 07:28:00 GMT"}), middle, middle + 1)
    part(ask({**later, "if-modified-since": "Wed, 21 Oct 2035 07:28:00 GMT"}), middle, middle + 1)
    # Several ranges at once: the whole file, as HTTP allows.
    whole(ask({"range": f"bytes=0-1,{middle}-{middle + 1}"}))
    whole(ask({"range": f"bytes={total + 9}-,0-1"}))
    # One range, in all its forms.
    part(ask({"range": "bytes=-8"}), total - 8, total - 1)
    past = ask({"range": f"bytes={total}-"})
    assert past.status_code == 416 and past.headers["content-range"] == f"bytes */{total}"


@pytest.mark.parametrize("form", ["mp3_id3", "flac_pad", "m4a_aac_end"])
def test_a_request_s_conditions_on_a_song_in_final_form(
    world: DeliveryWorld, a: FakeAddon, form: str
) -> None:
    """From the add-on's link (a probe, its start, a later range) and from what Shijhon
    holds of a play alike."""
    keeps(world, False)
    key = f"http-matrix-{form.replace('_', '-')}"
    song, _, source = song_of(world, [a], key, form, seconds=10)
    expected = world.final_form(song, source)
    tag = stream(world, song, method="HEAD").headers["etag"]
    assert tag.startswith('"sf-')

    def ask(headers: dict[str, str], method: str = "GET") -> httpx.Response:
        return stream(world, song, headers, method=method)

    matrix(ask, expected, tag, len(expected) // 2)
    assert stream(world, song).content == expected  # (all of it held by now)
    matrix(ask, expected, tag, len(expected) // 2)
    # The add-on was asked by its own tag alone, never by Shijhon's or the app's.
    own = {r["if_match"] for r in a.requests("audio")}
    assert own <= {None, f'"fake-{a.requests("audio")[0]["isrc"]}-{len(source)}"'}, own


def test_a_request_s_conditions_on_a_song_served_as_it_is(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """A file passed on as the add-on has it answers them the same way, by the add-on's
    tag."""
    keeps(world, False)
    song, fakes, source = song_of(world, [a], "http-matrix-wav", "wav", seconds=10)
    tag = f'"fake-{fakes[a].isrc}-{len(source)}"'

    def ask(headers: dict[str, str], method: str = "GET") -> httpx.Response:
        return stream(world, song, headers, method=method)

    matrix(ask, source, tag, len(source) // 2)


# --- a song that was kept is the library's -------------------------------------------------


@pytest.mark.parametrize("form", ["flac_pad", "mp3_id3"])
def test_a_kept_song_is_navidrome_s_also_for_a_request_that_names_shijhon_s_tag(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory, form: str
) -> None:
    """Kept exactly as it was served, the song's library file is the file its plays were
    sent: every request for it goes to Navidrome unchanged - the play's later ranges, a
    request that names the tag Shijhon gave, when Shijhon let go of what it held, and
    after a restart. No add-on is asked, and nothing is made again."""
    nd, tmp = navidrome_factory(), tmp_path_factory.mktemp(f"final-kept-{form}")
    addon = FakeAddon("A")
    addon.start()
    key = f"http-kept-{form.replace('_', '-')}"
    try:
        with delivery_world(nd, tmp, keep_streamed_audio=True) as before:
            before.add_source(addon)
            song, _, source = song_of(before, [addon], key, form, seconds=10)
            expected = before.final_form(song, source)
            total, middle = len(expected), len(expected) // 2
            first = stream(before, song)
            tag = first.headers["etag"]
            assert first.content == expected and kept(before, song).read_bytes() == expected
            addon.clear()

            def navidromes(world: DeliveryWorld) -> None:
                later = {"range": f"bytes={middle}-{middle + 1}"}
                bare = stream(world, song, later)
                assert bare.status_code == 206 and bare.content == expected[middle : middle + 2]
                assert "etag" not in bare.headers and "last-modified" in bare.headers
                # Its tag names no file of Navidrome's: a failed If-Range is the whole
                # library file (the same bytes), a failed If-Match its refusal.
                ranged = stream(world, song, {**later, "if-range": tag})
                assert ranged.status_code == 200 and ranged.content == expected
                assert stream(world, song, {**later, "if-match": tag}).status_code == 412
                again = stream(world, song, {"range": "bytes=0-", "if-none-match": tag})
                assert again.status_code == 206 and again.content == expected
                assert "etag" not in again.headers
                assert stream(world, song).content == expected
                assert addon.requests() == []

            play = before.services.deliverer.recent[-1].play
            navidromes(before)  # (the play's own app, its file still held)
            # Recent starts follows the play there: its later requests, Navidrome's answers
            # (until the app began the song anew).
            assert play is not None
            deadline = time.monotonic() + 10
            while not (len(play.later) >= 3 and all(r.ending for r in play.later)):
                assert time.monotonic() < deadline, "not noted in time"
                time.sleep(0.05)
            assert [(r.answered, r.status) for r in play.later] == [
                ("navidrome", 206), ("navidrome", 200), ("navidrome", 412)
            ]  # fmt: skip
            assert play.later[0].sent == 2 and play.later[1].sent == total
            let_go(before)
            navidromes(before)  # (nothing held any more)
            assert stream(before, song, {"range": f"bytes={total - 5}-"}, client="other").content
        with delivery_world(nd, tmp, keep_streamed_audio=True) as after:
            navidromes(after)  # (after a restart)
    finally:
        addon.stop()


def test_a_kept_song_whose_tags_are_corrected_stays_navidrome_s(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """Tags corrected in the kept file's tag space leave its size and its audio where they
    are: it is the library's file still, and a request that names Shijhon's tag gets
    Navidrome's answer - the file as it is now, never "not modified"."""
    key = "http-kept-retagged"
    song, _, source = song_of(world, [a], key, "mp3_id3", seconds=10)
    expected = world.final_form(song, source)
    first = stream(world, song)
    tag = first.headers["etag"]
    path = kept(world, song)
    assert path.read_bytes() == expected
    a.clear()
    from shijhon.placeholders import tags as tagging

    comments = tagging.raw_tags(path)
    comments["title"] = ["A Title Corrected Since"]
    marker = dict(json_tags(row(world, song)["tags"]))
    tagging.write_delivered(path, {**marker, **comments}, padding=finalform._within)
    now = path.read_bytes()
    assert len(now) == len(expected) and now != expected
    whole = stream(world, song, {"range": "bytes=0-", "if-none-match": tag})
    assert whole.status_code == 206 and whole.content == now
    middle = len(expected) // 2
    ranged = stream(world, song, {"range": f"bytes={middle}-", "if-range": tag})
    assert ranged.status_code == 200 and ranged.content == now
    assert stream(world, song, {"range": f"bytes={middle}-"}).content == now[middle:]
    assert a.requests() == []


def json_tags(tags: Any) -> dict[str, list[str]]:
    import json

    found: dict[str, list[str]] = json.loads(str(tags))
    return found


# --- an earlier file, as the safety net ---------------------------------------------------


def test_a_play_goes_on_with_its_file_when_a_download_put_another_one_in_the_library(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """A listener holds part of a song in final form; meanwhile a download puts the song
    in the library, tagged on its own - another file at other offsets. The play's later
    ranges stay on the file it began with, and so does an app that names it; a request for
    the whole file afresh, or one whose conditions name another file, is the library's."""
    keeps(world, False)  # (the play itself keeps nothing: the download does)
    song, _, source = song_of(world, [a], "http-download-wins", "flac_pad", seconds=20)
    expected = world.final_form(song, source)
    total, middle = len(expected), len(expected) // 2
    first = stream(world, song, {"range": f"bytes=0-{middle - 1}"})
    tag = first.headers["etag"]
    assert first.status_code == 206 and first.content == expected[:middle]
    assert world.client(client="downloader").request("download", {"id": song}).status_code == 200
    copy = kept(world, song).read_bytes()
    assert len(copy) != total and copy[middle : middle + 4096] != expected[middle : middle + 4096]
    # The play's own later ranges: its file, bare or named.
    bare = stream(world, song, {"range": f"bytes={middle}-{middle + 9999}"})
    assert bare.status_code == 206 and bare.content == expected[middle : middle + 10000]
    assert bare.headers["etag"] == tag
    named = stream(world, song, {"range": f"bytes={middle + 10000}-", "if-range": tag})
    assert named.status_code == 206 and named.content == expected[middle + 10000 :]
    assert named.headers["content-range"] == f"bytes {middle + 10000}-{total - 1}/{total}"
    # The whole file asked for afresh - no range - is the library's, for everyone.
    assert stream(world, song).content == copy
    assert stream(world, song, client="another-player").content == copy
    # What names another file is the library's to answer.
    stale = stream(world, song, {"range": f"bytes={middle}-", "if-range": '"stale"'}, client="x")
    assert stale.status_code == 200 and stale.content == copy


def test_another_add_on_s_file_never_has_the_first_one_s_tag(world: DeliveryWorld) -> None:
    """Two add-ons have the song as files of one size and - as each names its own - one
    entity tag, with other audio. Their outputs have tags of their own, and a play that
    began on the first one's file is not joined to the second one's bytes: when the first
    add-on's file is not to be had again, a request that says what it wants then
    (``If-Range``) gets the second one's whole file, under that file's tag."""
    world.clear_sources()
    a, b = world.addon("A"), world.addon("B")
    world.add_source(a)
    world.add_source(b)
    keeps(world, False)
    try:
        key = "http-two-resources"
        song, fakes, source = song_of(world, [a, b], key, "mp3_plain", seconds=20)
        other = world.tmp / f"{key}-other.mp3"
        shutil.copyfile(audio_form("mp3_plain", frequency_for(key) + 110, 20), other)
        fakes[b].audio = other
        theirs = other.read_bytes()
        assert len(theirs) == len(source) and theirs != source  # (one size, one tag)
        expected, second = world.final_form(song, source), world.final_form(song, theirs)
        middle = len(expected) // 2
        first = stream(world, song, {"range": f"bytes=0-{middle - 1}"})
        tag = first.headers["etag"]
        assert first.status_code == 206 and first.content == expected[:middle]
        assert {r["origin"] for r in a.requests("audio")} and not b.requests("audio")
        # The first add-on is gone: its link, and what Shijhon held of the play.
        let_go(world)
        settings = world.services.deliverer.settings
        ttl = settings.pin_ttl_seconds
        settings.pin_ttl_seconds = 0.0
        fakes[a].stream_status, fakes[a].available = 503, False
        try:
            # A bare range of the play: no other file's bytes at its offsets.
            bare = stream(world, song, {"range": f"bytes={middle}-"})
            assert bare.status_code != 206 or bare.content != second[middle:]
            assert bare.content != second[middle:]
            ranged = stream(world, song, {"range": f"bytes={middle}-", "if-range": tag})
            assert ranged.status_code == 200 and ranged.content == second
            assert ranged.headers["etag"] != tag and ranged.headers["etag"].startswith('"sf-')
            assert b.requests("audio")
        finally:
            settings.pin_ttl_seconds = ttl
    finally:
        world.clear_sources()
        keeps(world, True)


# --- one file for one link ------------------------------------------------------------------


def test_requests_at_once_and_a_tag_correction_between_them_get_one_file(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """A start and a seek are under way at once on a link not planned yet, and the song's
    tags are corrected while the add-on answers: both get the same file - one size, one
    tag, bytes that join - with the tags the link's first request had. The corrected tags
    are written when the song is kept, into its tag space."""
    key = "http-one-layout"
    song, fakes, source = song_of(world, [a], key, "mp3_id3", seconds=30)
    expected = world.final_form(song, source)
    total, middle = len(expected), len(expected) // 2
    fakes[a].first_byte_delay = 0.4
    release = catalog_release(key, f"Title {key}", f"Artist {key}", 1, seconds=30)
    renamed = dataclasses.replace(release.tracks[0], title="A Much Longer Title, Corrected Since")
    fresher = dataclasses.replace(release, tracks=(renamed,))
    with ThreadPoolExecutor(2) as pool:
        start = pool.submit(stream, world, song, {"range": f"bytes=0-{middle - 1}"})
        time.sleep(0.15)
        assert world.server.call(lambda: world.services.engine.retag(song, renamed, fresher))
        seek = pool.submit(stream, world, song, {"range": f"bytes={middle}-"})
        first, rest = start.result(), seek.result()
    assert first.status_code == 206 and rest.status_code == 206
    assert first.headers["etag"] == rest.headers["etag"]
    assert first.headers["content-range"] == f"bytes 0-{middle - 1}/{total}"
    assert rest.headers["content-range"] == f"bytes {middle}-{total - 1}/{total}"
    assert first.content + rest.content == expected
    # One request for the plan: the seek waited for the start's, and read no head itself.
    asked = [r["range"] for r in a.requests("audio")]
    assert len(asked) == 2 and "bytes=0-131071" not in asked[1:], asked
    path = kept(world, song)
    library = path.read_bytes()
    assert len(library) == total and library != expected
    info = world.client().ok("getSong", {"id": song})["song"]
    assert info["title"] == "A Much Longer Title, Corrected Since"


@pytest.mark.parametrize("form", ["mp3_id3", "flac_pad", "flac_nopad", "m4a_aac_fast"])
def test_a_first_request_mid_file_asks_the_add_on_twice_at_once(
    world: DeliveryWorld, a: FakeAddon, form: str
) -> None:
    """A seek into a file not planned yet: the file's first part and the audio are asked
    for at the same time - not one after the other -, and nothing after them."""
    keeps(world, False)
    key = f"http-cold-{form.replace('_', '-')}"
    song, fakes, source = song_of(world, [a], key, form, seconds=30)
    expected = world.final_form(song, source)
    total, middle = len(expected), len(expected) // 2
    # (Long enough that a slow machine's own time stays well below a second wait.)
    delay = fakes[a].first_byte_delay = 1.0
    began = time.monotonic()
    answer = stream(world, song, {"range": f"bytes={middle}-"})
    took = time.monotonic() - began
    assert answer.status_code == 206 and answer.content == expected[middle:]
    assert answer.headers["content-range"] == f"bytes {middle}-{total - 1}/{total}"
    asked = a.requests("audio")
    assert len(asked) == 2 and {r["range"] for r in asked} >= {"bytes=0-131071"}
    assert abs(asked[0]["at"] - asked[1]["at"]) < delay / 2  # (together, not in turn)
    assert took < delay * 2  # (one answer's wait, not two)
    fakes[a].first_byte_delay = 0.0


def test_a_probe_before_a_play_keeps_nothing(world: DeliveryWorld, a: FakeAddon) -> None:
    song, _, source = song_of(world, [a], "http-probe-first", "mp3_id3", seconds=5)
    expected = world.final_form(song, source)
    retention = world.services.deliverer.retention
    assert retention is not None
    held = len(retention._entries)
    probe = stream(world, song, method="HEAD")
    assert probe.status_code == 200 and probe.headers["content-length"] == str(len(expected))
    ranged = stream(world, song, {"range": "bytes=100-199"}, method="HEAD")
    assert ranged.status_code == 206
    time.sleep(0.5)
    # (Looked at before any GET: a probe holds no file and keeps none.)
    assert len(retention._entries) == held and row(world, song)["state"] == "placeholder"
    assert stream(world, song).content == expected
    assert kept(world, song).read_bytes() == expected


# --- a file whose size is not told -----------------------------------------------------------


@pytest.mark.parametrize("form", ["mp3_id3v1", "flac_pad", "m4a_aac_fast"])
def test_an_answer_of_a_size_not_told_is_in_final_form_too(
    world: DeliveryWorld, a: FakeAddon, form: str
) -> None:
    """An add-on whose whole answers tell no size (a body in chunks): the song is still
    its library file - sent without a size, as the add-on's is - and kept as it was sent.
    A range, whose answer does tell the size, is of the same file."""
    key = f"http-untold-{form.replace('_', '-')}"
    song, fakes, source = song_of(world, [a], key, form, seconds=10)
    fakes[a].untold_size = True
    expected = world.final_form(song, source)
    assert expected != source
    whole = stream(world, song)
    assert whole.status_code == 200 and whole.content == expected
    assert "content-length" not in whole.headers
    assert kept(world, song).read_bytes() == expected


def test_one_answer_of_a_size_not_told_does_not_make_the_link_plain(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    keeps(world, False)
    song, fakes, source = song_of(world, [a], "http-untold-then-told", "mp3_id3", seconds=10)
    expected = world.final_form(song, source)
    total, middle = len(expected), len(expected) // 2
    fakes[a].untold_size = True
    assert stream(world, song).content == expected
    fakes[a].untold_size = False
    later = stream(world, song, {"range": f"bytes={middle}-"}, client="second")
    assert later.status_code == 206 and later.content == expected[middle:]
    assert later.headers["content-range"] == f"bytes {middle}-{total - 1}/{total}"


# --- a play across its link's renewal --------------------------------------------------------


def test_a_play_without_a_tag_goes_on_when_its_add_on_begins_to_send_one(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """A play began on a file the add-on gave no entity tag; its link expires, and the new
    link's answers have one. It is the same file - shown by its first bytes, as for any
    file without a tag - and the play goes on with it: the same bytes at its offsets, under
    no tag, as it began."""
    keeps(world, False)
    song, fakes, source = song_of(world, [a], "http-tag-appears", "mp3_id3", seconds=20, etag=False)
    expected = world.final_form(song, source)
    total, middle = len(expected), len(expected) // 2
    first = stream(world, song, {"range": f"bytes=0-{middle - 1}"})
    assert first.status_code == 206 and "etag" not in first.headers
    assert first.content == expected[:middle]
    let_go(world)
    settings = world.services.deliverer.settings
    ttl = settings.pin_ttl_seconds
    settings.pin_ttl_seconds = 0.0  # its link expired
    fakes[a].etag = True  # ... and the add-on names its file from now on
    try:
        rest = stream(world, song, {"range": f"bytes={middle}-"})
    finally:
        settings.pin_ttl_seconds = ttl
    assert rest.status_code == 206 and rest.content == expected[middle:]
    assert rest.headers["content-range"] == f"bytes {middle}-{total - 1}/{total}"
    assert "etag" not in rest.headers
    assert len(a.requests("stream")) == 2  # (a new link to its file)


def test_the_last_bytes_of_a_song_shijhon_holds_come_from_what_it_holds(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """A range for a file's last bytes is resolved over the size of the play's own file:
    served from what Shijhon holds of it, with no request to the add-on."""
    keeps(world, False)
    song, _, source = song_of(world, [a], "http-suffix-held", "flac_pad", seconds=10)
    expected = world.final_form(song, source)
    assert stream(world, song).content == expected
    a.clear()
    last = stream(world, song, {"range": "bytes=-5000"})
    assert last.status_code == 206 and last.content == expected[-5000:]
    total = len(expected)
    assert last.headers["content-range"] == f"bytes {total - 5000}-{total - 1}/{total}"
    assert a.requests() == []

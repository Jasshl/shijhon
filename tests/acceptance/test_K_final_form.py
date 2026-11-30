"""Suite K (continued) — a placeholder's audio served in its final library form.

What a client is sent of a placeholder from a direct add-on link in MP3, native FLAC, M4A
(its index first or last), Ogg Opus or Ogg Vorbis is the song's library file already: the
add-on's audio with the placeholder's tags written in. Its size, its ranges and its entity
tag are that file's own from the first answer on - a probe's too -, and once all of it came,
exactly those bytes are in the library, so no later request can meet another file at the
same offsets. A DASH song joined in full is answered the same way. Other formats are served
and kept as before.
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
import mutagen
import pytest

from shijhon.delivery.dash import Dash
from shijhon.placeholders import tags as tagging
from tests.conftest import NavidromeFactory
from tests.harness.audio_forms import FINAL, UNCHANGED, audio_form, decoded
from tests.harness.dash_fixtures import dash_audio
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.engine import catalog_release
from tests.harness.fake_addon import FakeAddon, FakeTrack
from tests.harness.fragmented import fragmented_mp4
from tests.harness.library import frequency_for
from tests.harness.logs import collected

TYPES = {
    "mp3": "audio/mpeg", "flac": "audio/flac", "m4a": "audio/mp4", "opus": "audio/ogg",
    "ogg": "audio/ogg", "aac": "audio/aac", "oga": "audio/ogg", "mka": "audio/x-matroska",
    "wav": "audio/wav",
}  # fmt: skip


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[DeliveryWorld]:
    with delivery_world(
        navidrome_factory(), tmp_path_factory.mktemp("final"), keep_streamed_audio=True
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
    world.services.deliverer.settings.dash_start = "at_once"


def song_of(
    world: DeliveryWorld, a: FakeAddon, key: str, form: str, seconds: int = 3, **track: object
) -> tuple[str, FakeTrack, bytes]:
    """A placeholder whose add-on has a tone in the layout ``form``: its song ID, the
    add-on's track and the add-on's bytes."""
    song, fakes, _ = world.placeholder_track(key, [a], seconds=seconds, **track)
    source = audio_form(form, frequency_for(key), seconds)
    audio = world.tmp / f"{key}{source.suffix}"
    shutil.copyfile(source, audio)
    fakes[a].audio = audio
    fakes[a].content_type = TYPES[source.suffix[1:]]
    return song, fakes[a], audio.read_bytes()


def stream(
    world: DeliveryWorld, song: str, headers: dict[str, str] | None = None, **params: object
) -> httpx.Response:
    return world.client().request("stream", {"id": song, **params}, headers=headers)


def row(world: DeliveryWorld, song: str) -> dict[str, object]:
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


@pytest.mark.parametrize("form", sorted(FINAL))
def test_a_song_is_served_as_its_library_file_and_kept_as_it_was_served(
    world: DeliveryWorld, a: FakeAddon, form: str
) -> None:
    key = f"final-{form.replace('_', '-')}"
    song, _, source = song_of(world, a, key, form)
    expected = world.final_form(song, source)
    assert expected != source
    answer = stream(world, song)
    assert answer.status_code == 200 and answer.content == expected
    assert answer.headers["content-length"] == str(len(expected))
    # Its entity tag is Shijhon's own: never the add-on's, which names other bytes.
    assert answer.headers["etag"].startswith('"sf-')
    assert "fake-" not in answer.headers["etag"]
    # The plan was read off the play's own answer. (A file whose index comes last has
    # that index read before the answer's headers - by a request of its own, unless the
    # answer's first bytes held it already, as a small file's may: what its last part
    # is made of is settled before anything is promised of it.)
    assert 1 <= len(a.requests("audio")) <= (2 if "_end" in form else 1)
    # Exactly those bytes are the library's file.
    path = kept(world, song)
    assert path.suffix == f".{FINAL[form]}"
    assert path.read_bytes() == expected
    a.clear()
    again = stream(world, song)  # Navidrome's file now
    assert again.status_code == 200 and again.content == expected and a.requests() == []
    piece = stream(world, song, {"range": f"bytes={len(expected) // 2}-"})
    assert piece.status_code == 206 and piece.content == expected[len(expected) // 2 :]
    # Navidrome read the placeholder's tags and the audio's length from it.
    info = world.client().ok("getSong", {"id": song})["song"]
    assert info["id"] == song and info["suffix"] == FINAL[form]
    assert info["title"] == f"Title {key} Song 1" and info["artist"] == f"Artist {key}"
    assert info["album"] == f"Title {key}" and info["size"] == len(expected)
    assert info["duration"] == 3
    marker = tagging.marker_of(path)
    assert marker is not None and not marker.silence
    source_file = world.tmp / f"{key}{Path(audio_form(form).name).suffix}"
    assert decoded(path) == decoded(source_file)  # (the add-on's audio, sample for sample)
    assert mutagen.File(path).info.length == pytest.approx(mutagen.File(source_file).info.length)


@pytest.mark.parametrize("form", ["mp3_id3", "flac_pad", "m4a_aac_fast", "m4a_aac_end", "vorbis"])
def test_a_first_request_that_starts_mid_file_gets_the_final_file_s_bytes(
    world: DeliveryWorld, a: FakeAddon, form: str
) -> None:
    """A request that does not start at byte zero is answered in the same file's
    coordinates: the file's first bytes are asked of the add-on first - one request more,
    once, also for requests that come together."""
    key = f"final-mid-{form.replace('_', '-')}"
    song, _, source = song_of(world, a, key, form, seconds=30)
    expected = world.final_form(song, source)
    total, middle = len(expected), len(expected) // 2
    with ThreadPoolExecutor(2) as pool:
        ranges = (f"bytes={middle}-", f"bytes={middle + 4000}-{middle + 4999}")
        first, second = pool.map(lambda r: stream(world, song, {"range": r}), ranges)
    assert first.status_code == 206 and first.content == expected[middle:]
    assert first.headers["content-range"] == f"bytes {middle}-{total - 1}/{total}"
    assert second.status_code == 206 and second.content == expected[middle + 4000 : middle + 5000]
    assert second.headers["content-range"] == f"bytes {middle + 4000}-{middle + 4999}/{total}"
    assert first.headers["etag"] == second.headers["etag"]
    asked = [r["range"] for r in a.requests("audio")]
    # The head once, then the span each range maps to (one of them at least: the other may
    # come from what Shijhon holds of the first by then) - and, for a file whose index
    # comes last, that index for the range that reaches into it.
    most = 4 if "_end" in form else 3
    assert asked.count("bytes=0-131071") == 1 and 2 <= len(asked) <= most, asked
    assert len(a.requests("stream")) == 1
    # From then on a range costs the add-on what it did before: one request.
    a.clear()
    later = stream(world, song, {"range": f"bytes={total - 2000}-"})
    assert later.status_code == 206 and later.content == expected[-2000:]
    assert len(a.requests("audio")) <= 1 and a.requests("stream") == []
    start = stream(world, song, {"range": f"bytes=0-{middle - 1}"})
    assert start.status_code == 206 and start.content == expected[:middle]
    past = stream(world, song, {"range": f"bytes={total}-"})
    assert past.status_code == 416 and past.headers["content-range"] == f"bytes */{total}"
    # All of it came, in pieces: the library's file is the file those pieces were of.
    assert kept(world, song).read_bytes() == expected


def test_a_probe_describes_the_same_file_as_the_play(world: DeliveryWorld, a: FakeAddon) -> None:
    song, _, source = song_of(world, a, "final-probe", "mp3_id3", seconds=10)
    expected = world.final_form(song, source)
    client = world.client()
    cold = client.request("stream", {"id": song}, http_method="HEAD")
    assert cold.status_code == 200 and cold.content == b""
    assert cold.headers["content-length"] == str(len(expected))
    assert cold.headers["accept-ranges"] == "bytes" and cold.headers["etag"].startswith('"sf-')
    assert str(len(source)) not in (cold.headers["content-length"], cold.headers.get("etag"))
    ranged = client.request(
        "stream", {"id": song}, http_method="HEAD", headers={"range": "bytes=100-199"}
    )
    assert ranged.status_code == 206
    assert ranged.headers["content-range"] == f"bytes 100-199/{len(expected)}"
    # Known by now: a probe asks the add-on for nothing more.
    a.clear()
    warm = client.request("stream", {"id": song}, http_method="HEAD")
    assert warm.headers["content-length"] == str(len(expected)) and a.requests() == []
    assert warm.headers["etag"] == cold.headers["etag"]
    two = stream(world, song, {"range": "bytes=0-1"})  # (a player's two-byte probe)
    assert two.status_code == 206 and two.content == expected[:2]
    assert two.headers["content-range"] == f"bytes 0-1/{len(expected)}"
    assert a.requests() == []  # (Shijhon's own bytes: the tags)
    whole = stream(world, song)
    assert whole.content == expected and whole.headers["etag"] == cold.headers["etag"]
    assert row(world, song)["state"] == "placeholder" or kept(
        world, song
    )  # (a probe keeps nothing)


def test_its_entity_tag_names_the_final_file_before_and_after_it_is_kept(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """A request that names the file by the tag Shijhon gave is answered from that file;
    one whose ``If-Range`` names another - the add-on's own tag, which names other bytes
    that no client was sent - gets what HTTP gives it: the whole file as it is. Once the
    song is kept as it was served it is the library's, and Navidrome answers for it as for
    any library song: the same bytes at the same offsets."""
    song, _, source = song_of(world, a, "final-tag", "flac_pad", seconds=20)
    expected = world.final_form(song, source)
    total, middle = len(expected), len(expected) // 2
    retention = world.services.deliverer.retention
    assert retention is not None
    retention.enabled = False
    first = stream(world, song, {"range": f"bytes=0-{middle - 1}"})
    tag = first.headers["etag"]
    assert first.status_code == 206 and first.content == expected[:middle]
    named = stream(world, song, {"range": f"bytes={middle}-", "if-range": tag})
    assert named.status_code == 206 and named.content == expected[middle:]
    assert named.headers["etag"] == tag
    raw_tag = f'"fake-{a.requests("audio")[0]["isrc"]}-{len(source)}"'
    other = stream(world, song, {"range": f"bytes={middle}-", "if-range": raw_tag})
    # (Not the file it names: the whole file, under its own tag - never a range of it.)
    assert other.status_code == 200 and other.content == expected
    assert other.headers["etag"] == tag and "content-range" not in other.headers
    # The add-on is asked with its own tag, never with Shijhon's.
    assert {r["if_match"] for r in a.requests("audio")} <= {None, raw_tag}
    retention.enabled = True
    assert stream(world, song).content == expected
    path = kept(world, song)
    assert path.read_bytes() == expected
    a.clear()
    bare = stream(world, song, {"range": f"bytes={middle}-"})  # (as most players ask)
    assert bare.status_code == 206 and bare.content == expected[middle:]
    assert bare.headers["content-range"] == f"bytes {middle}-{total - 1}/{total}"
    assert "etag" not in bare.headers  # (Navidrome's answer: its files have no tag)
    # The tag Shijhon gave names no file of Navidrome's: its answer to it is the whole
    # library file - the same bytes -, which an app's cache takes in place of its own.
    after = stream(world, song, {"range": f"bytes={middle}-", "if-range": tag})
    assert after.status_code == 200 and after.content == expected
    assert a.requests("audio") == []  # (no add-on was asked for a song that is kept)


def test_an_add_on_without_a_strong_tag_gets_none_of_shijhon_s(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """Without a strong tag of the add-on's nothing tells that two of its answers are of
    the same bytes: the final file gets no tag made of a link, a size or the tags alone."""
    song, _, source = song_of(world, a, "final-untagged", "mp3_plain", seconds=10, etag=False)
    expected = world.final_form(song, source)
    middle = len(expected) // 2
    first = stream(world, song, {"range": f"bytes=0-{middle - 1}"})
    assert first.status_code == 206 and "etag" not in first.headers
    rest = stream(world, song, {"range": f"bytes={middle}-"})
    assert rest.status_code == 206 and "etag" not in rest.headers
    assert first.content + rest.content == expected
    assert kept(world, song).read_bytes() == expected


def test_tags_changed_before_the_keep_are_written_into_the_tag_space(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """The song's tags changed between its first answer and its keep (the catalog was read
    again): the file the app holds part of stays the file - its size and every audio offset
    - and the new tags are in the library's copy, inside the space kept for them."""
    key = "final-retagged"
    song, _, source = song_of(world, a, key, "flac_pad", seconds=10)
    expected = world.final_form(song, source)
    before = str(row(world, song)["tags"])
    middle = len(expected) // 2
    first = stream(world, song, {"range": f"bytes=0-{middle - 1}"})
    assert first.status_code == 206 and first.content == expected[:middle]
    release = catalog_release(key, f"Title {key}", f"Artist {key}", 1, seconds=10)
    renamed = dataclasses.replace(release.tracks[0], title="A Title Corrected Since")
    fresher = dataclasses.replace(release, tracks=(renamed,))
    assert world.server.call(lambda: world.services.engine.retag(song, renamed, fresher))
    assert str(row(world, song)["tags"]) != before
    with collected("shijhon.placeholders.engine") as log:
        rest = stream(world, song, {"range": f"bytes={middle}-"})
        # (The link's file is one file for its plays: the one its first answer was of.)
        assert rest.status_code == 206 and rest.content == expected[middle:]
        path = kept(world, song)
    assert any("written into its tag space" in line for line in log), log
    library = path.read_bytes()
    plan_space = len(expected) - len(source) + 8192 + 200  # (well past the tags)
    assert len(library) == len(expected) and library != expected
    assert library[plan_space:] == expected[plan_space:]  # (no audio byte moved)
    assert tagging.raw_tags(path)["title"] == ["A Title Corrected Since"]
    info = world.client().ok("getSong", {"id": song})["song"]
    assert info["title"] == "A Title Corrected Since" and info["duration"] == 10
    assert decoded(path) == decoded(world.tmp / f"{key}.flac")


def test_the_same_file_again_after_a_restart(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """An app that holds part of a song asks for the rest after Shijhon was restarted: the
    same source and the same tags give the same file again - its bytes, its size, its tag."""
    nd, tmp = navidrome_factory(), tmp_path_factory.mktemp("final-restart")
    addon = FakeAddon("A")
    addon.start()
    try:
        with delivery_world(nd, tmp) as before:
            before.add_source(addon)
            song, _, source = song_of(before, addon, "final-restart", "mp3_xing_id3", seconds=20)
            expected = before.final_form(song, source)
            middle = len(expected) // 2
            begun = stream(before, song, {"range": f"bytes=0-{middle - 1}"})
            assert begun.status_code == 206 and begun.content == expected[:middle]
            tag = begun.headers["etag"]
        with delivery_world(nd, tmp, keep_streamed_audio=True) as after:
            rest = stream(after, song, {"range": f"bytes={middle}-", "if-range": tag})
            assert rest.status_code == 206 and rest.content == expected[middle:]
            assert rest.headers["etag"] == tag
            assert rest.headers["content-range"].endswith(f"/{len(expected)}")
            whole = stream(after, song)
            assert whole.content == expected and whole.headers["etag"] == tag
            assert kept(after, song).read_bytes() == expected
    finally:
        addon.stop()


@pytest.mark.parametrize("tags", [True, False], ids=["strong-etags", "no-etags"])
def test_a_dash_song_served_at_once_is_the_same_file_again_after_a_restart(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory, tags: bool
) -> None:
    """A DASH song served at once (its native file): an app that holds its first half asks
    for the rest after Shijhon was restarted - the same segments and tags give the same
    file again, its bytes, size and tag, and that file is what is kept - when its segments
    have strong ETags. Without them the file is named by its link as well,
    and a new link after the restart is another file: the rest is the whole new file."""
    nd, tmp = navidrome_factory(), tmp_path_factory.mktemp(f"final-dash-restart-{tags}")
    addon = FakeAddon("A")
    addon.start()
    try:
        with delivery_world(nd, tmp) as before:
            before.add_source(addon)
            key = f"final-dash-restart-{tags}"
            song = dash_song(before, key, addon, segment_etag=tags)
            folder = dash_audio(key, SECONDS, "timeline", 1, "flac")
            expected = before.dash_form(song, folder)
            middle = len(expected) // 2
            begun = stream(before, song, {"range": f"bytes=0-{middle - 1}"})
            assert begun.status_code == 206 and begun.content == expected[:middle]
            tag = begun.headers["etag"]
            assert tag.startswith('"sf-') and begun.headers["content-type"] == "audio/flac"
        with delivery_world(nd, tmp, keep_streamed_audio=True) as after:
            rest = stream(after, song, {"range": f"bytes={middle}-", "if-range": tag})
            if not tags:
                assert rest.status_code == 200 and rest.headers["etag"] != tag
                assert rest.content == expected  # (the same bytes, named anew)
                return
            assert rest.status_code == 206 and rest.content == expected[middle:]
            assert rest.headers["etag"] == tag
            assert rest.headers["content-range"].endswith(f"/{len(expected)}")
            assert kept(after, song).read_bytes() == expected
    finally:
        addon.stop()


@pytest.mark.parametrize("form", UNCHANGED)
def test_other_formats_are_served_as_the_add_on_sends_them(
    world: DeliveryWorld, a: FakeAddon, form: str
) -> None:
    key = f"final-not-{form.replace('_', '-')}"
    song, fake, source = song_of(world, a, key, form)
    assert world.final_form(song, source) == source
    answer = stream(world, song)
    assert answer.status_code == 200 and answer.content == source
    assert answer.headers["etag"] == f'"fake-{fake.isrc}-{len(source)}"'  # (the add-on's own)
    assert len(a.requests("audio")) == 1  # (read once: the plan's look cost no request)
    piece = stream(world, song, {"range": "bytes=100-299"})
    assert piece.status_code == 206 and piece.content == source[100:300]
    path = kept(world, song)  # (kept as before: tagged then, in a container Navidrome reads)
    assert path.read_bytes() != source


def test_a_fragmented_mp4_is_served_as_the_add_on_sends_it(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    song, fakes, _ = world.placeholder_track("final-not-fragments", [a], seconds=4)
    audio = fragmented_mp4(world.tmp / "final-not-fragments.m4a", 440, 4)
    fakes[a].audio, fakes[a].content_type = audio, "audio/mp4"
    answer = stream(world, song)
    assert answer.status_code == 200 and answer.content == audio.read_bytes()
    assert kept(world, song).suffix == ".m4a"


def test_a_file_whose_size_is_not_told_is_the_song_s_file_too(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """Only a file's first part is rewritten: an answer that tells no size is sent in
    final form all the same, without a size of its own - and without a tag, which names a
    file of a known size."""
    song, _, source = song_of(world, a, "final-not-sized", "flac_pad", untold_size=True, etag=False)
    expected = world.final_form(song, source)
    answer = stream(world, song)
    assert answer.status_code == 200 and answer.content == expected != source
    assert "content-length" not in answer.headers and "etag" not in answer.headers
    assert kept(world, song).read_bytes() == expected


def test_an_m4a_of_a_size_not_told_whose_index_comes_last_is_served_as_it_is(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """Its size cannot be stated before its index is read: the one layout that needs it."""
    song, _, source = song_of(world, a, "final-not-sized-end", "m4a_aac_end", untold_size=True)
    answer = stream(world, song)
    assert answer.status_code == 200 and answer.content == source


def test_a_short_range_at_the_start_of_another_format_is_cut_to_what_was_asked(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """More than a short range is asked of the add-on for the plan; when its file is served
    as it is after all, the client still gets the range it asked for."""
    song, _, source = song_of(world, a, "final-not-short", "wav", seconds=4)
    answer = stream(world, song, {"range": "bytes=0-99"})
    assert answer.status_code == 206 and answer.content == source[:100]
    assert answer.headers["content-range"] == f"bytes 0-99/{len(source)}"
    assert answer.headers["content-length"] == "100"


def test_an_m4a_with_its_index_last_is_answered_without_waiting_for_its_audio(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """Its audio passes from the first byte, once its index - its last part, which is
    written anew - was read by a request of its own: what the whole file is is settled
    before the headers of an answer that has bytes of that part. A player then asks for
    the file's end (its index), which is there, and plays with what it has of both. A
    range that ends before the index reads none of it."""
    song, _, source = song_of(world, a, "final-rear", "m4a_aac_end", seconds=30, chunk_delay=0.01)
    expected = world.final_form(song, source)
    total = len(expected)
    assert total > len(source)
    tail_at = source.index(b"moov", len(source) // 2) - 4
    early = stream(world, song, {"range": "bytes=1000-1999"})
    assert early.status_code == 206 and early.content == expected[1000:2000]
    assert not any(str(r["range"]).startswith(f"bytes={tail_at}-") for r in a.requests("audio"))
    a.clear()
    began = time.monotonic()
    started = world.client().request("stream", {"id": song}, stream=True)
    try:
        assert started.status_code == 200 and started.headers["content-length"] == str(total)
        head = next(started.iter_bytes(64))
        assert time.monotonic() - began < 2.0  # (30 s of audio, sent slowly, is not waited for)
        asked = [r["range"] for r in a.requests("audio")]
        assert head == expected[: len(head)] and len(asked) == 2
        assert f"bytes={tail_at}-{len(source) - 1}" in asked  # (its index, and only that)
        a.clear()
        end = stream(world, song, {"range": f"bytes={tail_at}-"})
        assert end.status_code == 206 and end.content == expected[tail_at:]
        assert end.headers["content-range"] == f"bytes {tail_at}-{total - 1}/{total}"
        assert a.requests("audio") == []  # (made already: nothing more is asked for it)
    finally:
        started.close()
    assert stream(world, song).content == expected
    path = kept(world, song)
    assert path.read_bytes() == expected
    assert tagging.raw_tags(path)["©nam"] == ["Title final-rear Song 1"]


# --- DASH, joined in full ---------------------------------------------------------------

SECONDS = 6


@pytest.fixture
def dash(world: DeliveryWorld) -> Iterator[Dash]:
    joiner = world.services.deliverer.dash
    assert joiner is not None
    world.services.deliverer.settings.dash_start = "complete"
    yield joiner
    world.services.deliverer.settings.dash_start = "at_once"


def dash_song(world: DeliveryWorld, key: str, a: FakeAddon, mix: str = "flac", **track: Any) -> str:
    song, _, _ = world.placeholder_track(key, [], seconds=SECONDS)
    found = world.server.call(
        lambda: world.services.store.fetchone(
            "SELECT isrc FROM placeholders WHERE song_id = ?", [song]
        )
    )
    assert found is not None
    folder = dash_audio(key, SECONDS, "timeline", 1, mix)
    a.add(FakeTrack(isrc=str(found["isrc"]), audio=folder / "out.mpd", dash=folder, **track))
    return song


@pytest.mark.parametrize(("mix", "suffix"), [("flac", "flac"), ("mp3", "mp3")])
def test_a_dash_song_joined_in_full_is_served_as_its_library_file(
    world: DeliveryWorld, a: FakeAddon, dash: Dash, mix: str, suffix: str
) -> None:
    song = dash_song(world, f"final-joined-{mix}", a, mix)
    probe = world.client().request("stream", {"id": song}, http_method="HEAD")
    answer = stream(world, song)
    assert answer.status_code == 200
    served = answer.content
    assert probe.headers["content-length"] == str(len(served))
    assert probe.headers["etag"] == answer.headers["etag"]
    middle = len(served) // 2
    piece = stream(world, song, {"range": f"bytes={middle}-", "if-range": probe.headers["etag"]})
    assert piece.status_code == 206 and piece.content == served[middle:]
    path = kept(world, song)
    assert path.suffix == f".{suffix}"
    assert path.read_bytes() == served  # what was sent is what is kept
    raw = tagging.raw_tags(path)
    assert (raw.get("title") or raw.get("tit2")) == [f"Title final-joined-{mix} Song 1"]
    info = world.client().ok("getSong", {"id": song})["song"]
    assert info["suffix"] == suffix and info["duration"] == SECONDS
    assert info["size"] == len(served)
    a.clear()
    assert stream(world, song).content == served and a.requests() == []


def test_a_joined_dash_song_is_tagged_once_and_other_tags_get_a_copy(
    world: DeliveryWorld, a: FakeAddon, dash: Dash
) -> None:
    """The tags are written into the joined file itself, before its size and tag are
    told: one file is kept of the join, named as Shijhon's own (``sf-``). A link asked
    for after the song's tags were corrected gets a copy of it with the new ones - not
    joined again -, while the play that began goes on with its own file; a fetch for the
    library takes a file that is there."""
    retention = world.services.deliverer.retention
    assert retention is not None
    retention.enabled = False
    key = "final-joined-once"
    song = dash_song(world, key, a)
    before = len(dash._files)
    first = stream(world, song, {"range": "bytes=0-9999"})
    tag = first.headers["etag"]
    assert first.status_code == 206 and tag.startswith('"sf-')
    assert len(dash._files) == before + 1  # (the join's one file: no untagged one beside it)
    segments = len(a.requests("segment"))
    release = catalog_release(key, f"Title {key}", f"Artist {key}", 1, seconds=SECONDS)
    renamed = dataclasses.replace(release.tracks[0], title="A Title Corrected Since")
    fresher = dataclasses.replace(release, tracks=(renamed,))
    assert world.server.call(lambda: world.services.engine.retag(song, renamed, fresher))

    async def forget() -> None:
        world.services.deliverer._pins.clear()

    world.server.call(forget)  # (its link is found anew, with the song's tags now)
    other = world.client(client="another-app").request("stream", {"id": song})
    assert other.status_code == 200 and other.headers["etag"] not in (tag, None)
    assert other.headers["etag"].startswith('"sf-')
    assert b"A Title Corrected Since" in other.content[:8192]
    assert len(a.requests("segment")) == segments  # (a copy: nothing fetched again)
    assert len(dash._files) == before + 2
    # The play that began goes on with the file it began with.
    rest = stream(world, song, {"range": "bytes=10000-", "if-range": tag})
    assert rest.status_code == 206 and rest.headers["etag"] == tag
    assert b"A Title Corrected Since" not in (first.content + rest.content)[:8192]
    assert len(first.content + rest.content) == int(rest.headers["content-range"].split("/")[1])
    # A download takes a file that is there, and writes the row's tags itself.
    assert world.client().request("download", {"id": song}).status_code == 200
    assert len(a.requests("segment")) == segments
    assert kept(world, song).exists()


@pytest.mark.parametrize(("mix", "suffix"), [("flac", "flac"), ("mp3", "mp3")])
def test_a_dash_song_served_at_once_is_kept_as_the_file_it_was_sent(
    world: DeliveryWorld, a: FakeAddon, mix: str, suffix: str
) -> None:
    """Served at once, a DASH song is its audio as a native file with its tags, made while
    its segments arrive: what was sent is what is kept, and Navidrome answers for it."""
    song = dash_song(world, f"final-at-once-{mix}", a, mix)
    answer = stream(world, song)
    assert answer.status_code == 200 and answer.headers["etag"].startswith('"sf-')
    path = kept(world, song)
    assert path.suffix == f".{suffix}" and path.read_bytes() == answer.content
    info = world.client().ok("getSong", {"id": song})["song"]
    assert info["suffix"] == suffix and info["duration"] == SECONDS
    assert info["size"] == len(answer.content)
    a.clear()
    assert stream(world, song).content == answer.content and a.requests() == []

"""Suite K (continued) - the later ranges of a play whose song went into the library.

A web player loads a song ahead, Shijhon keeps the stream in the library (another file:
tagged, other offsets), and minutes later the player asks for the rest of the file it
holds. Those bytes are the add-ons' file's, never Navidrome's copy at the same offsets:

- when the app began the song anew meanwhile but got no audio for that start (it left
  before the first byte): the play it has goes on;
- when the app asks for the song's start again (a range from byte zero) while Shijhon
  holds the play's file: a web player joins that start to the rest of the file it kept;
- when the request names the file it holds by its entity tag (``If-None-Match``,
  ``If-Range``: a browser's cache asks so), whatever Shijhon remembers of the listener's
  plays - also nothing, as after a restart: the add-ons' file, also for a start; the
  library's copy only as the last resort, when that file is not to be had;
- a new play (a whole file asked for, another app's, or once the file is no longer held)
  gets the library's file, and so do its later ranges.

The songs here come as raw ADTS AAC, which is served as the add-on sends it and kept as an
M4A: another file. A format served in its final library form is kept as it was served, and
needs none of this (``test_K_final_form.py``).
"""

from __future__ import annotations

import shutil
import socket
import subprocess
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.conftest import NavidromeFactory
from tests.harness.audio_forms import audio_form
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.fake_addon import FakeAddon, FakeTrack
from tests.harness.library import frequency_for
from tests.harness.logs import collected

APP = "web-player"  # one app, as a web player's two audio elements are


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[DeliveryWorld]:
    with delivery_world(
        navidrome_factory(), tmp_path_factory.mktemp("later"), keep_streamed_audio=True
    ) as w:
        yield w


@pytest.fixture
def a(world: DeliveryWorld) -> Iterator[FakeAddon]:
    world.clear_sources()
    addon = world.addon("A")
    world.add_source(addon)
    yield addon
    world.clear_sources()


def stream(world: DeliveryWorld, song: str, wanted: str, **conditions: str) -> httpx.Response:
    return world.client(client=APP).request(
        "stream", {"id": song}, headers={"range": wanted, **conditions}
    )


def row(world: DeliveryWorld, song: str) -> dict[str, Any]:
    found = world.server.call(
        lambda: world.services.store.fetchone(
            "SELECT state, path, isrc FROM placeholders WHERE song_id = ?", [song]
        )
    )
    assert found is not None
    return dict(found)


def library_copy(world: DeliveryWorld, song: str, timeout: float = 20.0) -> bytes:
    """Until the song's audio is in the library: that file's bytes."""
    deadline = time.monotonic() + timeout
    while (found := row(world, song))["state"] != "delivered":
        assert time.monotonic() < deadline, "the song's audio did not go into the library"
        time.sleep(0.1)
    return world.services.engine.layout.absolute(str(found["path"])).read_bytes()


def tag_of(fake: FakeTrack) -> str:
    """The entity tag the add-on gives the song's file (passed on with Shijhon's answers)."""
    return f'"fake-{fake.isrc}-{fake.audio.stat().st_size}"'


def adts_track(
    world: DeliveryWorld, a: FakeAddon, key: str
) -> tuple[str, dict[FakeAddon, FakeTrack], Path]:
    """A placeholder whose add-on has raw ADTS AAC (``placeholder_track``'s answer): its
    library copy, an M4A, has other bytes at every offset."""
    song, fakes, _ = world.placeholder_track(key, [a])
    audio: Path = world.tmp / f"{key}.aac"
    shutil.copyfile(audio_form("adts", frequency_for(key)), audio)
    fakes[a].audio, fakes[a].content_type = audio, "audio/aac"
    return song, fakes, audio


def long_adts(world: DeliveryWorld, a: FakeAddon, key: str, **track: Any) -> tuple[str, FakeTrack]:
    """A song of a few megabytes (raw ADTS AAC): its library copy, an M4A, has other bytes
    at every later offset."""
    song, _, _ = world.placeholder_track(key, [], seconds=60)
    audio: Path = world.tmp / f"{key}.aac"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
         "anoisesrc=d=60:c=pink:a=0.3:r=44100:seed=7", "-ac", "2", "-c:a", "aac", "-b:a", "320k",
         "-f", "adts", str(audio)],
        check=True,
    )  # fmt: skip
    isrc = str(row(world, song)["isrc"])
    return song, a.add(FakeTrack(isrc=isrc, audio=audio, content_type="audio/aac", **track))


@pytest.mark.parametrize("condition", ["if-none-match", "if-range"])
def test_a_later_range_that_names_the_add_ons_file_gets_that_file(
    world: DeliveryWorld, a: FakeAddon, condition: str
) -> None:
    """The app loaded the song from the add-ons, the song was kept, and the app began it
    anew, asking for the whole file (the library's file, as a new play gets) - but its
    cache still holds the first file, and asks for the rest of that one by its entity tag:
    the add-ons' file, also for the ranges that follow without a tag, and for its start
    asked again (the play goes on with that file now). A new play is the library's
    again."""
    song, fakes, audio = adts_track(world, a, f"later-named-{condition}")
    data, tag = audio.read_bytes(), tag_of(fakes[a])
    first = stream(world, song, "bytes=0-")
    assert first.content == data and first.headers["etag"] == tag
    copy = library_copy(world, song)
    middle = len(data) // 2
    assert copy[middle:] != data[middle:] and len(copy) != len(data)
    again = world.client(client=APP).request("stream", {"id": song})
    assert again.content == copy  # a new play: the library's
    asked = len(a.requests("audio"))
    with collected("shijhon.access") as access:
        later = stream(world, song, f"bytes={middle}-", **{condition: tag})
        line = f"asked bytes={middle}- ({condition})"  # (written once the request is over)
        deadline = time.monotonic() + 5
        while not any(line in told for told in access):
            assert time.monotonic() < deadline, access
            time.sleep(0.02)
    if condition == "if-none-match":  # (the app has that file: nothing to send)
        assert later.status_code == 304 and later.content == b""
    else:
        assert later.status_code == 206 and later.content == data[middle:]
        assert later.headers["content-range"] == f"bytes {middle}-{len(data) - 1}/{len(data)}"
    assert later.headers["etag"] == tag
    rest = stream(world, song, f"bytes={middle + 100}-")  # (as a browser asks on, untagged)
    assert rest.status_code == 206 and rest.content == data[middle + 100 :]
    assert len(a.requests("audio")) == asked  # from the audio Shijhon holds of that play
    assert stream(world, song, "bytes=0-").content == data  # the play goes on with it
    assert world.client(client=APP).request("stream", {"id": song}).content == copy
    assert stream(world, song, "bytes=0-").content == copy  # (a new play's)
    assert stream(world, song, f"bytes={middle}-").content == copy[middle:]


def test_a_start_the_app_left_unanswered_leaves_its_play_on_its_file(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """A web player loads the song (its first megabyte comes), asks for it from byte zero
    once more and drops that request before any byte: it holds the first answer's audio
    and nothing else. The song is kept meanwhile; the rest the player asks for later is
    the add-ons' file's, and so is its start asked for again. Asking for the whole file
    is a new play: the library's."""
    song, fake = long_adts(world, a, "later-unanswered", chunk_delay=0.01)
    data = fake.audio.read_bytes()
    client = world.client(client=APP)
    answer = client.request("stream", {"id": song}, headers={"range": "bytes=0-"}, stream=True)
    chunks = answer.iter_raw(16384)  # (kept: a dropped reader closes the connection)
    got = b""
    while len(got) < 65536:
        got += next(chunks)
    fake.first_byte_delay = 1.0  # the add-on's next answer is slow to start
    query = str(httpx.QueryParams([*client.auth_params(), ("id", song)]))
    with socket.create_connection(("127.0.0.1", world.server.port)) as sock:
        sock.sendall(
            f"GET /rest/stream?{query} HTTP/1.1\r\nHost: x\r\nRange: bytes=0-\r\n\r\n".encode()
        )
        time.sleep(0.3)  # (it leaves before the first byte)
    time.sleep(1.2)
    fake.first_byte_delay = 0.0
    copy = library_copy(world, song)  # the first answer was read on to the file's end
    answer.close()
    at = len(got)
    assert copy[at:] != data[at:]
    later = stream(world, song, f"bytes={at}-")
    assert later.status_code == 206 and later.content == data[at:]
    assert stream(world, song, "bytes=0-1").content == data[:2]  # its start, of that file
    assert stream(world, song, f"bytes={at}-").content == data[at:]
    assert client.request("stream", {"id": song}).content == copy  # a new play: the library's
    assert stream(world, song, f"bytes={at}-").content == copy[at:]


def test_a_start_asked_again_gets_the_play_s_file_while_shijhon_holds_it(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """A web player loads the song ahead from the add-ons, the song is kept, and when it
    plays the player asks for its start again, with no condition: it joins that start to
    the rest of the file it kept (a decode error, and a stuck song, when the start is
    Navidrome's copy). So the start is the add-ons' file's while Shijhon holds it, and so
    are the ranges after it. Another app's start is a new play: the library's; and so is
    the same app's once the file is no longer held."""
    song, fakes, audio = adts_track(world, a, "later-again")
    data, tag = audio.read_bytes(), tag_of(fakes[a])
    assert stream(world, song, "bytes=0-").content == data
    copy = library_copy(world, song)
    middle = len(data) // 2
    assert copy != data and copy[middle:] != data[middle:]
    asked = len(a.requests("audio"))
    again = stream(world, song, "bytes=0-")
    assert again.status_code == 206 and again.content == data
    assert again.headers["content-range"] == f"bytes 0-{len(data) - 1}/{len(data)}"
    assert again.headers["etag"] == tag
    assert stream(world, song, "bytes=0-65535").content == data[:65536]
    assert stream(world, song, f"bytes={middle}-").content == data[middle:]
    assert len(a.requests("audio")) == asked  # from the file Shijhon holds
    other = world.client(client="another-player")
    assert other.request("stream", {"id": song}, headers={"range": "bytes=0-"}).content == copy
    retention = world.services.deliverer.retention
    assert retention is not None

    async def drop() -> None:
        for entry in list(retention._entries.values()):
            retention._drop(entry, "dropped by the test")

    world.server.call(drop)
    assert stream(world, song, "bytes=0-").content == copy
    assert stream(world, song, f"bytes={middle}-").content == copy[middle:]


def kept_and_asked_again(
    world: DeliveryWorld, a: FakeAddon, key: str
) -> tuple[str, bytes, bytes, str]:
    """A song the app played from the add-ons, kept in the library meanwhile: its id, the
    add-ons' file, the library's copy and the add-ons' entity tag."""
    song, fakes, audio = adts_track(world, a, key)
    data = audio.read_bytes()
    assert stream(world, song, "bytes=0-").content == data
    copy = library_copy(world, song)
    assert copy != data
    return song, data, copy, tag_of(fakes[a])


def test_a_start_asked_again_with_conditions_on_the_held_file(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """A start asked again with conditions that name the held file is answered as HTTP
    answers them for that file: unchanged (304) when the app says it has it, its bytes when
    the range is asked for that file - and the play goes on with it."""
    song, data, _, tag = kept_and_asked_again(world, a, "later-again-conditions")
    unchanged = stream(world, song, "bytes=0-65535", **{"if-none-match": tag})
    assert unchanged.status_code == 304 and unchanged.content == b""
    assert unchanged.headers["etag"] == tag
    ranged = stream(world, song, "bytes=0-", **{"if-range": tag})
    assert ranged.status_code == 206 and ranged.content == data
    matched = stream(world, song, "bytes=0-99", **{"if-match": tag})
    assert matched.status_code == 206 and matched.content == data[:100]
    assert stream(world, song, f"bytes={len(data) // 2}-").content == data[len(data) // 2 :]


@pytest.mark.parametrize(
    ("conditions", "wanted"),
    [
        ({"if-match": '"another"'}, 412),  # another file's: Navidrome's refusal
        ({"if-range": '"another"'}, 200),  # another file's: the whole library copy
        ({"if-modified-since": "Mon, 01 Jan 2024 00:00:00 GMT"}, 206),  # a date: Navidrome's
        ({}, None),  # several ranges: Navidrome's answer (the range parameter below)
    ],
)
def test_a_start_asked_again_that_names_another_file_is_navidrome_s(
    world: DeliveryWorld, a: FakeAddon, conditions: dict[str, str], wanted: int | None
) -> None:
    """Conditions that name another file than the one held, or a date (only Navidrome's
    answers carry one), and several ranges at once, are not the held file's to answer:
    Navidrome answers them for the library's copy, as before."""
    key = f"later-again-other-{len(conditions)}-{wanted}"
    song, _, copy, _ = kept_and_asked_again(world, a, key)
    if wanted is None:
        several = stream(world, song, "bytes=0-9,100-109")
        assert several.headers["content-type"].startswith("multipart/byteranges")
        assert "etag" not in several.headers  # (Navidrome's: the held file has the add-on's)
        return
    answer = stream(world, song, "bytes=0-", **conditions)
    assert answer.status_code == wanted
    if wanted in (200, 206):
        assert answer.content == copy


def test_a_start_that_names_a_held_file_gets_it_when_no_play_of_it_is_known(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """The app's play of the song is no longer known as one from the add-ons (it asked
    for the whole file in between: the library's), but its cache still holds the add-ons'
    file and asks for its start by that file's entity tag: unchanged (304), then the rest
    with ``If-Range`` - that file, and the play goes on with it. A start naming a file
    nobody holds is Navidrome's."""
    song, data, copy, tag = kept_and_asked_again(world, a, "later-named-start")
    assert world.client(client=APP).request("stream", {"id": song}).content == copy
    unchanged = stream(world, song, "bytes=0-99", **{"if-none-match": tag})
    assert unchanged.status_code == 304 and unchanged.headers["etag"] == tag
    rest = stream(world, song, "bytes=100-", **{"if-range": tag})
    assert rest.status_code == 206 and rest.content == data[100:]
    middle = len(data) // 2
    assert stream(world, song, f"bytes={middle}-").content == data[middle:]
    other = world.client(client="another-player")
    unknown = other.request(
        "stream", {"id": song}, headers={"range": "bytes=0-", "if-none-match": '"other"'}
    )
    assert unknown.status_code == 206 and unknown.content == copy


def test_two_starts_asked_again_at_once_both_get_the_held_file(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """The app asks for the song's start twice at once (a cache's two requests): neither
    takes the other for a new play elsewhere - both get the add-ons' file."""
    song, data, _, _ = kept_and_asked_again(world, a, "later-again-twice")
    with ThreadPoolExecutor(2) as pool:
        answers = list(pool.map(lambda _: stream(world, song, "bytes=0-"), range(2)))
    assert [answer.content == data for answer in answers] == [True, True]
    middle = len(data) // 2
    assert stream(world, song, f"bytes={middle}-").content == data[middle:]


def test_a_start_asked_again_answers_its_conditions_in_their_order(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """Conditions in RFC 9110's order: ``If-None-Match`` naming the held file is 304
    whatever ``If-Range`` says, and a date beside the tag condition it stands in for (as a
    browser's cache sends both) is not looked at."""
    song, _, _, tag = kept_and_asked_again(world, a, "later-again-order")
    dated = {"if-none-match": tag, "if-modified-since": "Mon, 01 Jan 2024 00:00:00 GMT"}
    assert stream(world, song, "bytes=0-99", **dated).status_code == 304
    ranged = {"if-none-match": tag, "if-range": '"another"'}
    assert stream(world, song, "bytes=0-99", **ranged).status_code == 304


def test_a_play_whose_file_is_no_longer_to_be_had_goes_on_with_the_library_s_copy(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """A play from the add-ons whose song went into the library loses its file (Shijhon let
    it go, the link expired and the add-on gives none): the library's copy at those offsets
    is the last resort - a browser reads one broken answer and loads the song anew, where an
    error or a refusal left it asking for that file again - and the play is the library's
    from then on: the add-on is not asked again."""
    song, fakes, audio = adts_track(world, a, "later-last-resort")
    data, fake = audio.read_bytes(), fakes[a]
    assert stream(world, song, "bytes=0-").content == data
    copy = library_copy(world, song)
    middle = len(data) // 2
    assert copy[middle:] != data[middle:]
    retention = world.services.deliverer.retention
    assert retention is not None

    async def drop() -> None:
        for entry in list(retention._entries.values()):
            retention._drop(entry, "dropped by the test")

    world.server.call(drop)
    settings = world.services.deliverer.settings
    ttl = settings.pin_ttl_seconds
    settings.pin_ttl_seconds = 0.0  # its link expired
    fake.stream_status, fake.expire_after = 503, 0  # and the add-on gives none
    try:
        later = stream(world, song, f"bytes={middle}-")
        assert later.status_code == 206 and later.content == copy[middle:]
        asked = len(a.requests())
        assert stream(world, song, f"bytes={middle + 10}-").content == copy[middle + 10 :]
        assert len(a.requests()) == asked
    finally:
        settings.pin_ttl_seconds = ttl
        fake.stream_status, fake.expire_after = None, None


def test_a_file_named_that_shijhon_no_longer_knows_is_found_again_or_the_library_s(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """Shijhon knows no play of the song (as after a restart; here it was downloaded into
    the library). A later range that names a file nobody has gets the library's copy as
    the last resort (a refusal would leave a browser's cache asking for that file again
    and again; the copy is one broken answer, and the next load is clean); one that names
    none, or only a date, is Navidrome's as always - and so is one that names a tag
    Shijhon gave a file in final form which it does not hold: no add-on is asked for it,
    and nothing is made again.

    (An M4A, which a download takes: the file an app holds of it is the song's final
    form, with the tag Shijhon gave it; the download's copy is tagged on its own.)"""
    song, data, tag = served_m4a(world, a, "later-unknown")
    assert world.client().request("download", {"id": song}).status_code == 200
    copy = library_copy(world, song)
    middle = len(data) // 2
    assert copy[middle:] != data[middle:]
    assert stream(world, song, f"bytes={middle}-").content == copy[middle:]
    dated = stream(world, song, "bytes=0-0").headers["last-modified"]
    assert stream(world, song, f"bytes={middle}-", **{"if-range": dated}).content == copy[middle:]
    other = world.client(client="another-player")
    gone = other.request(
        "stream", {"id": song}, headers={"range": f"bytes={middle}-", "if-none-match": '"gone"'}
    )
    assert gone.status_code == 206 and gone.content == copy[middle:]
    again = other.request("stream", {"id": song}, headers={"range": f"bytes={middle}-"})
    assert again.status_code == 206 and again.content == copy[middle:]
    assert other.request("stream", {"id": song}).content == copy
    assert tag.startswith('"sf-')
    a.clear()
    for condition in ("if-none-match", "if-range"):
        named = stream(world, song, f"bytes={middle}-", **{condition: tag})
        assert "etag" not in named.headers  # (Navidrome's answer)
        if condition == "if-range":  # (not its file: the whole library file)
            assert named.status_code == 200 and named.content == copy
        else:
            assert named.status_code == 206 and named.content == copy[middle:]
    assert stream(world, song, f"bytes={middle}-", **{"if-match": tag}).status_code == 412
    assert a.requests() == []


def test_a_file_as_the_add_on_has_it_named_after_a_restart_is_asked_of_the_add_ons(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """Shijhon knows nothing of the song's add-on file any more (as after a restart), and
    the library's copy is another file. A later range that names the add-on's own file -
    one passed on as the add-on has it, under the add-on's tag - gets that file by a new
    link, its answer checked against the tag. (``If-Match`` gets Navidrome's 412 for the
    library copy first, which has no tag: that answer is not relayed.)"""
    for condition in ("if-range", "if-match"):
        song, fakes, audio = adts_track(world, a, f"later-raw-{condition}")
        data, tag = audio.read_bytes(), tag_of(fakes[a])
        earlier = world.client(client="earlier")
        assert earlier.request("stream", {"id": song}).content == data
        copy = library_copy(world, song)
        middle = len(data) // 2
        assert copy[middle:] != data[middle:]
        retention = world.services.deliverer.retention
        assert retention is not None

        async def drop(retention: Any = retention) -> None:
            for entry in list(retention._entries.values()):
                retention._drop(entry, "dropped by the test")

        world.server.call(drop)
        world.server.call(_forget(world.services.deliverer))
        a.clear()
        found = stream(world, song, f"bytes={middle}-", **{condition: tag})
        assert found.status_code == 206 and found.content == data[middle:]
        assert found.headers["etag"] == tag and a.requests("audio")


def _forget(deliverer: Any) -> Any:
    async def forget() -> None:
        deliverer._pins.clear()
        deliverer._known.clear()

    return forget


def served_m4a(world: DeliveryWorld, a: FakeAddon, key: str) -> tuple[str, bytes, str]:
    """A placeholder whose add-on has an M4A, of which an app once got an answer that
    Shijhon knows nothing of any more: its id, the file that app was served (the song's
    final form) and the entity tag it was given with it."""
    song, _, audio = world.placeholder_track(key, [a], fmt="m4a", content_type="audio/mp4")
    probe = world.client(client="earlier").request("stream", {"id": song}, http_method="HEAD")
    world.server.call(_forget(world.services.deliverer))
    return song, world.final_form(song, audio), probe.headers["etag"]

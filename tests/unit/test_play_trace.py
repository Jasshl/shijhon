"""What notes a play's answers for Recent starts (``intercept._Followed``): a play's trace
is begun only by its current generation's first answer, a later answer is "renewed" only
when its own request used a new link, and an add-on answer read on that broke off is a
failed delivery."""

from __future__ import annotations

import itertools
import time
from types import SimpleNamespace
from typing import Any, cast

from shijhon.delivery.intercept import Interceptor, _Followed
from shijhon.delivery.plays import Opened
from shijhon.delivery.traces import PlayTrace, Routing
from shijhon.proxy.upstream import SENT_WHOLE

PLAY: Any = (("listener", "app"), "demo:1", None)


async def _nothing() -> None:
    return None


class Stub:
    """The interceptor's parts a report uses."""

    _trace_of = Interceptor._trace_of
    _note = Interceptor._note
    _heard_first = Interceptor._heard_first
    _link = staticmethod(Interceptor._link)

    def __init__(self) -> None:
        self._plays: dict[Any, tuple[int, bool]] = {}
        self._traces: dict[Any, tuple[int, PlayTrace]] = {}
        self._heard: dict[Any, Any] = {}
        self._reports: dict[Any, Any] = {}
        self.deliverer = SimpleNamespace(clock=time.monotonic)


def _call(range_header: str | None = None) -> Any:
    headers = [(b"range", range_header.encode())] if range_header else []
    return SimpleNamespace(headers=headers, arrived=time.monotonic())


def _routing() -> Routing:
    return Routing(time.time(), "Title", "Artist", "play", "A", 0.1, ())


def _first(routing: Routing, pin: Any = None) -> Opened:
    headers = [(b"content-length", b"1000")]
    return Opened(200, headers, None, _nothing, "A", routing=routing, pin=pin)


def _report(
    by: Stub, range_header: str | None, number: int, result: Opened, starts: bool = False
) -> _Followed:
    """What notes ``result`` for generation ``number`` of the play."""
    by_: Any = by
    return _Followed(by_, _call(range_header), (PLAY, number), result.status, result.headers,
                     result, starts)  # fmt: skip


def _later() -> Opened:
    return Opened(206, [], None, _nothing)


def test_an_older_generation_s_first_answer_does_not_take_the_play() -> None:
    by = Stub()
    newer, older = _routing(), _routing()
    by._plays[PLAY] = (2, True)  # (the listener's play is generation 2 now)
    second = _report(by, None, 2, _first(newer), True)
    first = _report(by, None, 1, _first(older), True)
    second.first()
    first.first()  # (generation 1's answer, its bytes going out after generation 2's)
    assert newer.play is not None and older.play is None
    assert by._traces[PLAY] == (2, newer.play)
    later = _report(by, "bytes=500-", 2, Opened(206, [], None, _nothing))
    later.first()
    later.ended(10, SENT_WHOLE)
    assert len(newer.play.later) == 1 and newer.play.later[0].answered == "held"


def test_only_the_request_that_used_a_new_link_is_renewed() -> None:
    """Two requests on one link: one of them had its answers by a link renewed in place,
    the other one streamed on what it had - only the first is "renewed"."""
    by = Stub()
    routing = _routing()
    by._plays[PLAY] = (1, True)
    pin = SimpleNamespace(created=time.monotonic() - 60, size=None, length=None)
    start = _report(by, None, 1, _first(routing, pin), True)
    start.first()
    link: Any = pin
    renewing = Opened(206, [], None, _nothing, "A", pin=link, relinked=[1, 1])
    streaming = Opened(206, [], None, _nothing, "A", pin=link, relinked=[0, 0])
    for result in (renewing, streaming):
        report = _report(by, "bytes=500-", 1, result)
        report.first()
        report.ended(10, SENT_WHOLE)
    assert routing.play is not None
    assert [later.answered for later in routing.play.later] == ["renewed", "link"]


def test_an_answer_read_on_that_broke_off_is_a_failed_delivery() -> None:
    by = Stub()
    routing = _routing()
    by._plays[PLAY] = (1, True)
    result = _first(routing)
    result.capture = SimpleNamespace(broke="ReadError")  # type: ignore[assignment]
    report = _report(by, None, 1, result, True)
    report.first()
    report.ended(400, SENT_WHOLE)
    assert routing.play is not None
    assert (routing.play.sent, routing.play.ending) == (400, "delivery failed (ReadError)")


def test_a_resume_is_inferred_from_where_the_bytes_stopped() -> None:
    by = Stub()
    routing = _routing()
    by._plays[PLAY] = (1, True)
    start = _report(by, None, 1, _first(routing), True)
    start.first()
    start.ended(300, "the client disconnected")
    assert routing.play is not None and routing.play.next == 300
    nothing = _report(by, "bytes=300-", 1, _later())
    nothing.ended(0, "delivery failed (OSError)")  # (no bytes: where they stopped stays)
    assert routing.play.next == 300 and routing.play.later[0].seconds is None
    again = _report(by, "bytes=300-", 1, _later())
    again.first()
    assert routing.play.later[-1].what == "resume"


class Heard(Stub):
    now_playing = Interceptor.now_playing
    hearing = Interceptor.hearing
    note_report = Interceptor.note_report


KEY = ("listener", "app", "demo:1")  # (account, client, song)


def test_now_playing_holds_only_for_that_play() -> None:
    from shijhon.delivery.intercept import _Heard

    by = Heard()
    pin: Any = SimpleNamespace(kind=None, kbps=None, size=4_000_000, length=None)
    by._heard[KEY] = _Heard(PLAY, 1, pin, "mp3", 320, "audio/mpeg")
    by._plays[PLAY] = (1, True)
    assert by.now_playing("listener", "app", "demo:1", 100.0) == ("mp3", "audio/mpeg", 320)
    assert by.now_playing("listener", "app", "demo:2", 100.0) is None  # (another song)
    assert by.now_playing("Listener", "app", "demo:1", 100.0) is None  # (another account)
    assert by.now_playing("listener", "other", "demo:1", 100.0) is None  # (another player)
    by._plays[PLAY] = (2, False)  # (the listener began the song anew)
    assert by.now_playing("listener", "app", "demo:1", 100.0) is None
    # Its format not known: nothing to say.
    by._heard[KEY] = _Heard(PLAY, 2, None, None, None, "audio/mpeg")
    by._plays[PLAY] = (2, True)
    assert by.now_playing("listener", "app", "demo:1", 100.0) is None


def test_the_bitrate_is_the_file_s_average_over_its_measured_length() -> None:
    """A format told without its bitrate (M4A, Opus): the file's size over the length its
    first bytes told - the song's listed length only when none was told."""
    from shijhon.delivery.intercept import _Heard

    by = Heard()
    by._plays[PLAY] = (1, True)
    by._heard[KEY] = _Heard(PLAY, 1, None, "m4a", None, "application/x", 130_603, 8.0)
    # (Its listed length, 315 s, would make it 4 kbit/s.)
    assert by.now_playing("listener", "app", "demo:1", 315.0) == ("m4a", "audio/mp4", 131)
    by._heard[KEY] = _Heard(PLAY, 1, None, "m4a", None, "audio/mp4", 130_603, None)
    assert by.now_playing("listener", "app", "demo:1", 8.0) == ("m4a", "audio/mp4", 131)


def _start(by: Stub, status: int = 200, kind: bytes = b"audio/mpeg") -> tuple[_Followed, Routing]:
    routing = _routing()
    by._plays[PLAY] = (1, True)
    headers = [(b"content-type", kind), (b"content-length", b"1000")]
    result = Opened(status, headers, None, _nothing, "A", kind="mp3", kbps=128, routing=routing)
    return _report(by, None, 1, result, True), routing


def test_a_format_is_shown_only_once_audio_reached_the_client() -> None:
    by = Heard()
    left, routing = _start(by)
    left.ended(0, "the client disconnected")  # (no byte of it went out)
    assert routing.play is not None and routing.play.sent == 0  # (Diagnostics has it)
    assert by._heard == {}
    sent, _ = _start(by)
    sent.first()
    assert by.now_playing("listener", "app", "demo:1", 100.0) == ("mp3", "audio/mpeg", 128)


def test_a_document_is_no_audio() -> None:
    """A refusal Navidrome sends with a body (a 416 in text, a Subsonic error with status
    200) has its bytes counted, never a time to first audio."""
    by = Heard()
    start, routing = _start(by)
    start.first()
    for status, kind in ((416, b"text/plain"), (200, b"application/json")):
        result = Opened(status, [(b"content-type", kind)], None, _nothing)
        report = _report(by, "bytes=9-", 1, result)
        report.first()
        report.ended(15, SENT_WHOLE)
    assert routing.play is not None
    assert [(r.seconds, r.sent) for r in routing.play.later] == [(None, 15), (None, 15)]


class Starts(Heard):
    """The interceptor's record of listeners' plays, for ``_starting``."""

    _starting = Interceptor._starting
    _set_play = Interceptor._set_play
    _drop_play = Interceptor._drop_play
    _not_heard = Interceptor._not_heard
    _starts = staticmethod(Interceptor._starts)

    def __init__(self) -> None:
        super().__init__()
        self._play_numbers = itertools.count()
        self._earlier: dict[Any, Any] = {}
        self._at_addons: dict[str, int] = {}
        self._decided: dict[Any, Any] = {}
        self._files: dict[Any, Any] = {}
        self._named: dict[Any, Any] = {}


def _stream(**params: str) -> Any:
    return SimpleNamespace(name="stream", headers=[], get=params.get)


def test_a_new_start_of_the_song_in_any_form_ends_what_is_shown() -> None:
    """The player begins the song anew for a format and bitrate (another play of it, which
    Navidrome converts): the earlier play's format is no longer shown, though that play is
    still on record under its own form."""
    from shijhon.delivery.intercept import _Heard

    by = Starts()
    who: Any = ("listener", "app")
    ctx: Any = SimpleNamespace(head=False)
    start = by._starting(_stream(id="s"), ctx, who, "demo:1")
    assert start is not None
    by._plays[start[0]] = (start[1], True)  # (it began at the add-ons)
    by._heard[KEY] = _Heard(start[0], start[1], None, "mp3", 320, "audio/mpeg")
    assert by.now_playing("listener", "app", "demo:1", 100.0) is not None
    by._starting(_stream(id="s", format="opus", maxBitRate="96"), ctx, who, "demo:1")
    assert by._plays[start[0]] == (start[1], True)  # (still on record)
    assert by.now_playing("listener", "app", "demo:1", 100.0) is None
    assert not by.hearing()  # (nothing left to read Navidrome's answer for)


def _streamed(by: Heard, address: str = "192.0.2.7", started: float | None = None) -> Any:
    """A play of the song from the add-ons by the account's client "app" at ``address``."""
    from shijhon.delivery.intercept import _Heard

    by._plays[PLAY] = (1, True)
    began = time.monotonic() if started is None else started
    found = _Heard(PLAY, 1, None, "mp3", 320, "audio/mpeg", started=began, address=address)
    by._heard[KEY] = found
    return found


def test_a_report_under_another_client_name_links_to_the_play() -> None:
    """An app that streams as "app" and reports as "app Mac", from the same address, as
    the play begins: the "app Mac" entry shows the play's format."""
    by = Heard()
    _streamed(by)
    by.note_report("listener", "app Mac", "192.0.2.7", "demo:1")
    assert by.now_playing("listener", "app Mac", "demo:1", 100.0) == ("mp3", "audio/mpeg", 320)


def test_a_report_that_came_before_the_stream_links_too() -> None:
    """The report comes a moment before the stream's first audio (its "now playing"
    report commits a catalog song): linked once the play's first audio is noted."""
    by = Heard()
    by.note_report("listener", "app Mac", "192.0.2.7", "demo:1")
    routing = _routing()
    by._plays[PLAY] = (1, True)
    headers = [(b"content-type", b"audio/mpeg"), (b"x-forwarded-for", b"192.0.2.7")]
    result = Opened(200, headers, None, _nothing, "A", kind="mp3", kbps=320, routing=routing)
    call: Any = SimpleNamespace(headers=headers, arrived=time.monotonic())
    report = _Followed(cast(Any, by), call, (PLAY, 1), 200, headers, result, True)
    report.first()
    assert by.now_playing("listener", "app Mac", "demo:1", 100.0) == ("mp3", "audio/mpeg", 320)


def test_reports_that_are_not_the_same_app_do_not_link() -> None:
    by = Heard()
    _streamed(by)
    by.note_report("listener", "phone", "192.0.2.99", "demo:1")  # (another address)
    by.note_report("other", "app Mac", "192.0.2.7", "demo:1")  # (another account)
    by.note_report("listener", "tablet", "192.0.2.7", "demo:2")  # (another song)
    for user, player in (("listener", "phone"), ("other", "app Mac"), ("listener", "tablet")):
        assert by.now_playing(user, player, "demo:1", 100.0) is None
    late = Heard()
    _streamed(late, started=time.monotonic() - 120)  # (the play began two minutes ago)
    late.note_report("listener", "app Mac", "192.0.2.7", "demo:1")
    assert late.now_playing("listener", "app Mac", "demo:1", 100.0) is None


def test_an_app_that_reports_under_its_stream_name_is_not_linked() -> None:
    """The stream's own client reports the song: its entry is exact, and another client
    name's report (another app on that address) shows nothing."""
    by = Heard()
    _streamed(by)
    by.note_report("listener", "app", "192.0.2.7", "demo:1")
    by.note_report("listener", "app Mac", "192.0.2.7", "demo:1")
    assert by.now_playing("listener", "app", "demo:1", 100.0) is not None
    assert by.now_playing("listener", "app Mac", "demo:1", 100.0) is None


def test_two_plays_a_report_could_mean_show_nothing() -> None:
    from shijhon.delivery.intercept import _Heard

    by = Heard()
    _streamed(by)
    second: Any = (("listener", "app2"), "demo:1", None)
    by._plays[second] = (2, True)
    by._heard[("listener", "app2", "demo:1")] = _Heard(
        second, 2, None, "flac", 900, "audio/flac", started=time.monotonic(), address="192.0.2.7"
    )
    by.note_report("listener", "app Mac", "192.0.2.7", "demo:1")
    assert by.now_playing("listener", "app Mac", "demo:1", 100.0) is None

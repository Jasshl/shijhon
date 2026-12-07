"""A Last.fm key Last.fm refuses (error 33: its account lacks Last.fm Pro) is no outage:
it is remembered for a day, never asked with again meanwhile, and is told apart from a
failing Last.fm in similar songs, tags, the history import and the key check."""

from __future__ import annotations

from typing import cast

import httpx
import pytest
from pydantic import SecretStr

from shijhon.config import PlaylistSettings
from shijhon.playlists import history as history_module
from shijhon.playlists.facts import Tags, TagsUnavailable
from shijhon.playlists.history import HISTORY_REFUSED, REFUSAL_SECONDS, History
from shijhon.playlists.model import Connection, PlaylistError
from shijhon.playlists.similar import KeyRefused, Similarity, SimilarUnavailable
from shijhon.store import Store
from tests.harness.fake_lastfm import KEY, FakeLastFm

pytestmark = pytest.mark.anyio
SECRET = SecretStr(KEY)
SONG = [("Ana Brandt", "Paper Boats")]


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def history(lastfm: FakeLastFm, clock: Clock | None = None) -> History:
    found = History(cast(Store, None), PlaylistSettings())
    found.http = httpx.AsyncClient(transport=lastfm.transport())
    if clock is not None:
        found.refusals.clock = clock
    return found


def connection(key: str = KEY) -> Connection:
    return Connection(
        user_id="owner",
        username="owner",
        token=SecretStr("native-secret"),
        salt=SecretStr("salt"),
        history_user="listener",
        history_key=SecretStr(key),
    )


async def test_a_refused_key_is_remembered_and_not_asked_with_again() -> None:
    lastfm = FakeLastFm()
    lastfm.refuse = True
    asking = Similarity(history(lastfm))
    with pytest.raises(KeyRefused):
        await asking.tracks(SECRET, SONG, 50)
    assert len(lastfm.requests) == 1
    assert asking.refused(SECRET)
    # Neither songs nor artists are asked of Last.fm with it again; another key is.
    with pytest.raises(KeyRefused):
        await asking.tracks(SECRET, SONG, 50)
    with pytest.raises(KeyRefused):
        await asking.artists(SECRET, "Ana Brandt", 15)
    assert len(lastfm.requests) == 1
    with pytest.raises(KeyRefused):
        await asking.artists(SecretStr("another-invented-key"), "Ana Brandt", 15)
    assert len(lastfm.requests) == 2
    # It is a failure of the source for every caller that handles one.
    assert issubclass(KeyRefused, SimilarUnavailable)


async def test_a_refusal_is_forgotten_after_a_day() -> None:
    lastfm = FakeLastFm()
    lastfm.refuse = True
    clock = Clock()
    asking = Similarity(history(lastfm, clock))
    with pytest.raises(KeyRefused):
        await asking.artists(SECRET, "Ana Brandt", 15)
    clock.now += REFUSAL_SECONDS - 1
    assert asking.refused(SECRET)
    clock.now += 2
    assert not asking.refused(SECRET)
    lastfm.refuse = False
    lastfm.artists["Ana Brandt"] = ["Ilse Marek"]
    assert (await asking.artists(SECRET, "Ana Brandt", 15)).items == ["Ilse Marek"]


async def test_the_key_is_never_logged(caplog: pytest.LogCaptureFixture) -> None:
    lastfm = FakeLastFm()
    lastfm.refuse = True
    asking = Similarity(history(lastfm))
    with caplog.at_level("DEBUG", logger="shijhon"), pytest.raises(KeyRefused):
        await asking.tracks(SECRET, SONG, 50)
    with pytest.raises(KeyRefused):
        await asking.tracks(SECRET, SONG, 50)
    # (httpx's own request log, which names the URL, is silenced by the app: ``log.py``.)
    ours = [r for r in caplog.records if r.name.startswith("shijhon")]
    assert KEY not in " ".join(r.getMessage() for r in ours)
    # Once, not at every request.
    assert sum("refused" in r.getMessage() for r in ours) == 1


@pytest.mark.parametrize("status", [500, 503])
async def test_an_outage_is_not_a_refusal(status: int) -> None:
    lastfm = FakeLastFm()
    lastfm.status = status
    asking = Similarity(history(lastfm))
    for _ in range(2):
        with pytest.raises(SimilarUnavailable) as raised:
            await asking.tracks(SECRET, SONG, 50)
        assert not isinstance(raised.value, KeyRefused)
    assert len(lastfm.requests) == 2  # asked again each time
    assert not asking.refused(SECRET)


async def test_a_timeout_and_other_errors_are_not_refusals() -> None:
    lastfm = FakeLastFm()
    for body in (b'{"error": 29, "message": "Rate limit exceeded"}', b"not json"):
        lastfm.body = body
        asking = Similarity(history(lastfm))
        with pytest.raises(SimilarUnavailable) as raised:
            await asking.artists(SECRET, "Ana Brandt", 15)
        assert not isinstance(raised.value, KeyRefused)
        assert not asking.refused(SECRET)


async def test_tags_with_a_refused_key_are_unavailable_and_asked_for_once() -> None:
    lastfm = FakeLastFm()
    lastfm.refuse = True
    found = history(lastfm)
    tags = Tags(cast(Store, None), found)
    owner = connection()
    for _ in range(3):
        with pytest.raises(TagsUnavailable):
            await tags.request(owner, "track.getTopTags", artist="Ana Brandt", track="Boats")
    assert len(lastfm.requests) == 1
    assert found.refusals.refused(owner.history_key)


async def test_the_history_import_says_what_last_fm_wants() -> None:
    lastfm = FakeLastFm()
    lastfm.refuse = True
    found = history(lastfm)
    for method in ("user.getRecentTracks", "track.getSimilar", "track.getInfo"):
        with pytest.raises(PlaylistError) as raised:
            await found.ask(connection(), method, user="listener")
        assert str(raised.value) == HISTORY_REFUSED
    assert "Pro" in HISTORY_REFUSED and "API key" not in HISTORY_REFUSED
    # The refusal is remembered for radio and tags too.
    assert found.refusals.refused(SecretStr(KEY))


async def test_other_history_failures_keep_their_message() -> None:
    lastfm = FakeLastFm()
    lastfm.status = 503
    found = history(lastfm)
    with pytest.raises(PlaylistError) as raised:
        await found.ask(connection(), "user.getRecentTracks", user="listener")
    assert "Check the profile and API key" in str(raised.value)
    assert not found.refusals.refused(SecretStr(KEY))


@pytest.mark.usefixtures("real_key_check")
async def test_a_key_check_tells_refused_accepted_and_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(history_module, "CHECK_SECONDS", 1.5)  # (pace: 2 a second)
    lastfm = FakeLastFm()
    lastfm.refuse = True
    found = history(lastfm)
    assert await found.check_key(SECRET) is False
    assert found.refusals.refused(SECRET)
    # Asked afresh: a key whose account got Pro is accepted at once.
    lastfm.refuse = False
    lastfm.tracks[("Cher", "Believe")] = [("Ilse Marek", "Low Tide")]
    assert await found.check_key(SECRET) is True
    assert not found.refusals.refused(SECRET)
    # An outage tells nothing.
    lastfm.status = 503
    assert await found.check_key(SECRET) is None
    assert not found.refusals.refused(SECRET)
    # ... and never clears a refusal known before: only an answer with similar songs does.
    lastfm.status = 200
    lastfm.refuse = True
    assert await found.check_key(SECRET) is False
    lastfm.refuse = False
    lastfm.status = 503
    assert await found.check_key(SECRET) is None
    assert found.refusals.refused(SECRET)
    lastfm.status = 200
    lastfm.delay = 3.0
    assert await found.check_key(SECRET) is None  # (timed out)
    assert found.refusals.refused(SECRET)
    lastfm.delay = 0.0
    assert await found.check_key(SECRET) is True
    assert not found.refusals.refused(SECRET)


async def test_the_key_check_is_no_request_in_other_tests() -> None:
    lastfm = FakeLastFm()
    assert await history(lastfm).check_key(SECRET) is None
    assert lastfm.requests == []

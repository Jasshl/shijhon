"""Published songs teach their sources only from their owner's own listening."""

from __future__ import annotations

import pytest

from shijhon.playlists.model import Track, music_key
from shijhon.taste.feedback import Learning, learning, mark_loves
from shijhon.taste.logs import Exposure
from tests.unit.test_taste import DAY, NOW, World
from tests.unit.test_taste import world as world

pytestmark = pytest.mark.anyio


def test_source_shares_are_normalized_after_both_limits() -> None:
    sources = ("together", "similar", "sound")
    assert Learning().shares(()) == {}
    assert Learning().shares(["together"]) == {"together": 1.0}
    assert Learning().shares(sources) == pytest.approx(dict.fromkeys(sources, 1 / 3))
    learned = Learning({"together": 0.9, "similar": 0.1, "sound": 0.01})
    assert learned.shares(sources) == pytest.approx(
        {"together": 0.6, "similar": 0.25, "sound": 0.15}
    )
    assert learned.shares(sources[:2]) == pytest.approx({"together": 0.6, "similar": 0.4})
    many = learned.shares([*sources, "catalog", "navidrome", "adapter.one", "adapter.two"])
    assert sum(many.values()) == pytest.approx(1)
    assert many["together"] > many["catalog"] > many["sound"] > 0


async def test_a_provider_earns_credit_without_also_crediting_the_display_category(
    world: World,
) -> None:
    world.now = NOW - DAY
    async with world.store.transaction() as db:
        await world.logs.expose(
            db,
            "u1",
            "agent",
            "a",
            [Exposure("s1", {"source": "similar", "provider": 1, "via_catalog": 1})],
        )
    world.logs.played("u1", "Tempo", [("s1", world.now + 15)], "scrobble")
    await world.logs.flush()
    world.now = NOW
    assert set((await learning(world.taste, "u1")).rates) == {"catalog"}


async def test_a_song_credits_all_its_sources_once_and_other_lists_teach_nothing(
    world: World,
) -> None:
    world.now = NOW - 180 * DAY
    async with world.store.transaction() as db:
        await world.logs.expose(
            db,
            "u1",
            "agent",
            "a",
            [
                Exposure("s1", {"source": "similar", "via_together": 1}),
                Exposure("s1", {"source": "similar"}),
                Exposure("s2", {"source": "sound"}),
                Exposure("s3", {"source": "sound"}),
            ],
        )
        await world.logs.expose(db, "u2", "agent", "a", [Exposure("s1", {"source": "other"})])
        await world.logs.expose(db, "u1", "radio", "seed", [Exposure("s1", {"source": "radio"})])
    world.logs.played(
        "u1",
        "Tempo",
        [
            ("s1", world.now + 15),
            ("s1", world.now + 5),
            ("s2", world.now - 1),
            ("s3", world.now + 15 * DAY),
        ],
        "scrobble",
    )
    world.logs.played("u2", "Tempo", [("s2", world.now + 1)], "report")
    await world.logs.flush()
    world.now = NOW
    result = await learning(world.taste, "u1")
    # The play fades to half. The duplicate position and replay add nothing, and
    # the other two songs have plays only outside the publication's 14 days.
    assert result.rates == pytest.approx(dict.fromkeys(["similar", "together"], 3.5 / 20.5))
    assert not result.ignored
    assert await learning(world.taste, "u2") == Learning()


async def test_negative_evidence_needs_three_started_songs_and_ignoring_needs_time(
    world: World,
) -> None:
    await world.song("s4", "album", [("a1", "Mira Quill")])
    async with world.store.transaction() as db:
        await world.logs.expose(
            db,
            "u1",
            "mix",
            "run",
            [
                Exposure("s1", {"source": "similar"}),
                Exposure("s2", {"source": "similar"}),
                Exposure("s3", {"source": "together"}),
                Exposure("s4", {"source": "sound"}, catalog_id="sh.tr.demo.also4"),
            ],
        )
        await db.executemany(
            "INSERT INTO taste_skips(owner_id, app, started_at, song_id, kind, listened)"
            " VALUES ('u1','Tempo',?,?,?,?)",
            [(NOW + 1, "s1", "definite", 5), (NOW + 6, "s2", "probable", 45)],
        )
    world.now += DAY
    assert await learning(world.taste, "u1") == Learning()
    world.logs.now_playing("u1", "Tempo", "s3", 0)
    await world.logs.flush()
    early = await learning(world.taste, "u1")
    assert early.rates == pytest.approx({"similar": 3 / (20 + 1.5 * 0.5 ** (1 / 180))})
    assert not early.ignored
    world.now += 13 * DAY
    result = await learning(world.taste, "u1")
    assert result.ignored == {"s4", "sh.tr.demo.also4"}
    assert result.ignored_keys == {music_key("Mira Quill", "T")}
    assert result.rates["sound"] == pytest.approx(3 / (20 + 0.2 * 0.5 ** (14 / 180)))
    assert await world.steering.undo_skip("u1", "Tempo", NOW + 1)
    assert await learning(world.taste, "u1") == Learning()
    world.logs.played("u1", "Tempo", [("s1", NOW + 60), ("s4", NOW + 120)], "scrobble")
    await world.logs.flush()
    heard = await learning(world.taste, "u1")
    assert heard.rates["sound"] > 0.15
    assert not heard.ignored
    await world.steering.set_preferences(
        "u1",
        stop_learning=True,
        new_music="rolling",
        mix_percent=80,
        prompt_percent=90,
        agent_percent=90,
    )
    assert await learning(world.taste, "u1") == Learning()


async def test_loves_are_consumed_at_publication_even_with_learning_off(world: World) -> None:
    await world.steering.set_preferences(
        "u1",
        stop_learning=True,
        new_music="rolling",
        mix_percent=80,
        prompt_percent=90,
        agent_percent=90,
    )
    song = Track(id="sh.tr.demo.s1", artist="Mira Quill", title="Low Tide")
    for owner in ("u1", "u2"):
        await world.steering.steer(owner, "love", "song", song.id, source="dashboard")
    await world.steering.steer("u1", "love", "song", "s2", source="dashboard")
    with pytest.raises(RuntimeError):
        async with world.store.transaction() as db:
            await mark_loves(db, "u1", [song], ["native1"], NOW)
            raise RuntimeError("Publication interrupted")
    assert (await learning(world.taste, "u1")).loves == ("s2", song.id)
    async with world.store.transaction() as db:
        await mark_loves(db, "u1", [song], ["native1"], NOW)
    assert (await learning(world.taste, "u1")).loves == ("s2",)
    assert (await learning(world.taste, "u2")).loves == (song.id,)
    assert len(await world.steering.entries("u1")) == 2  # both reactions still steer taste


async def test_catalog_love_published_from_the_librarys_matching_edition(world: World) -> None:
    original = Track(
        id="sh.tr.demo.original",
        artist="Ines Marrow",
        title="Salt Wind",
        isrc="ZZSHJ2600001",
        source="love",
    )
    live = original.model_copy(update={"id": "sh.tr.demo.live", "title": "Salt Wind (Live)"})
    for pick in original, live:
        await world.steering.steer("u1", "love", "song", pick.id, track=pick, source="dashboard")
    matched = original.model_copy(update={"id": "sh.tr.demo.match", "album": "Later Edition"})
    async with world.store.transaction() as db:
        await mark_loves(db, "u1", [matched], ["native1"], NOW)
    assert (await learning(world.taste, "u1")).loves == (live.id,)

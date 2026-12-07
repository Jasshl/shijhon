"""The library's album grouping as Shijhon records and follows it
(``navidrome/album_rule.py``), against a stand-in for Navidrome's two answers."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import anyio
import pytest

from shijhon.matching.grouping import DEFAULT_RULE, PREVIOUS_RULE, AlbumRule
from shijhon.navidrome.album_rule import AlbumGrouping, unfollowed
from shijhon.navidrome.client import NavidromeError
from shijhon.store import Store


class Navidrome:
    """``/api/library/{id}`` and ``/api/config/`` as Navidrome 0.65 answers them."""

    def __init__(self, own: str = "", configured: str | None = DEFAULT_RULE) -> None:
        self.library_id = 2
        self.own = own  # the library's "Album grouping" ("": the global one)
        self.configured = configured  # the global PID.Album (None: not shown)
        self.down = False
        self.asked: list[str] = []

    async def native_json(self, method: str, path: str, **kwargs: Any) -> Any:
        self.asked.append(path)
        if self.down:
            raise NavidromeError("refused", status=None, unsent=True)
        if path == f"library/{self.library_id}":
            return {"id": self.library_id, "name": "Music", "pidAlbum": self.own}
        if path == "config/":
            if self.configured is None:
                raise NavidromeError("not found", status=404)
            return {"id": "config", "config": {"PID": {"Album": self.configured}}}
        raise AssertionError(path)


def test_an_upgraded_library_keeps_its_rule_and_new_ones_get_the_default(
    tmp_path: Path,
) -> None:
    async def run() -> None:
        upgraded = Navidrome(own=PREVIOUS_RULE)
        store = await Store.open(tmp_path / "db")
        grouping = AlbumGrouping(upgraded, store)  # type: ignore[arg-type]
        decision = await grouping.decide(fresh=True)
        assert decision.state == "following" and decision.adding is None
        assert (await grouping.rule()).spec == PREVIOUS_RULE
        assert await grouping.recorded() == PREVIOUS_RULE
        assert "config/" not in upgraded.asked  # (the library's own rule decides)
        await store.close()

        fresh = Navidrome()
        store = await Store.open(tmp_path / "other")
        grouping = AlbumGrouping(fresh, store)  # type: ignore[arg-type]
        assert (await grouping.rule()).spec == DEFAULT_RULE
        await store.close()

    anyio.run(run)


def test_a_changed_rule_pauses_additions_until_set_back_or_kept(tmp_path: Path) -> None:
    async def run() -> None:
        navidrome = Navidrome(own=PREVIOUS_RULE)
        store = await Store.open(tmp_path / "db")
        grouping = AlbumGrouping(navidrome, store)  # type: ignore[arg-type]
        assert await grouping.adding_refused() is None
        navidrome.own = ""  # the override cleared: the global default applies
        why = await grouping.adding_refused()
        assert why is not None and "changed" in why
        assert await grouping.completing_refused() == why
        decision = grouping.decision
        assert decision.state == "changed" and decision.recorded == PREVIOUS_RULE
        assert decision.rule is not None and decision.rule.spec == DEFAULT_RULE
        # Set back (also written otherwise: Navidrome reads names in any case and spacing).
        navidrome.own = PREVIOUS_RULE.upper().replace(",", " , ")
        assert await grouping.adding_refused() is None
        # Changed again, then kept on the dashboard: noted, additions go on.
        navidrome.own = ""
        assert await grouping.adding_refused() is not None
        with pytest.raises(ValueError):  # (another than the one shown: changed again)
            await grouping.accept("admin", PREVIOUS_RULE)
        kept = await grouping.accept("admin", DEFAULT_RULE)
        assert kept.state == "following" and await grouping.adding_refused() is None
        row = await store.fetchone("SELECT spec, accepted_by FROM album_grouping")
        assert row is not None and tuple(row) == (DEFAULT_RULE, "admin")
        await store.close()

    anyio.run(run)


@pytest.mark.parametrize(
    ("spec", "state"),
    [
        ("folder", "by folder"),
        ("musicbrainz_albumid|folder,album", "by folder"),
        ("album_legacy", "not followable"),
        ("albumartistid,album,discsubtitle", "not followable"),
    ],
)
def test_a_rule_fills_cannot_follow_stops_completing_albums_only(
    tmp_path: Path, spec: str, state: str
) -> None:
    async def run() -> None:
        store = await Store.open(tmp_path / "db")
        grouping = AlbumGrouping(Navidrome(own=spec), store)  # type: ignore[arg-type]
        decision = await grouping.decide(fresh=True)
        assert decision.state == state
        assert decision.adding is None  # catalog albums are still added
        assert decision.completing is not None
        await store.close()

    anyio.run(run)


def test_which_rules_fills_can_follow() -> None:
    assert not unfollowed(AlbumRule.parse(DEFAULT_RULE))
    assert not unfollowed(AlbumRule.parse(PREVIOUS_RULE))
    assert not unfollowed(AlbumRule.parse("albumartistid,album,catalognumber"))  # copied
    assert "folder" in unfollowed(AlbumRule.parse("folder"))
    assert "discsubtitle" in unfollowed(AlbumRule.parse("album,discsubtitle"))


def test_a_rule_that_cannot_be_read_pauses_additions(tmp_path: Path) -> None:
    """No grouping of the library's own and the configuration not shown: the global rule
    (which may be any) is not guessed. The library's own grouping is read without it."""

    async def run() -> None:
        store = await Store.open(tmp_path / "db")
        navidrome = Navidrome(configured=None)
        grouping = AlbumGrouping(navidrome, store)  # type: ignore[arg-type]
        decision = await grouping.decide(fresh=True)
        assert decision.state == "not shown" and decision.rule is None
        assert decision.adding is not None and "DevUIShowConfig" in decision.adding
        assert await grouping.completing_refused() is not None
        assert await grouping.recorded() is None  # (nothing noted from a guess)
        with pytest.raises(ValueError):
            await grouping.accept("admin", DEFAULT_RULE)
        navidrome.own = PREVIOUS_RULE
        assert await grouping.adding_refused() is None
        assert await grouping.recorded() == PREVIOUS_RULE
        await store.close()

    anyio.run(run)


def test_while_navidrome_does_not_answer_nothing_is_added(tmp_path: Path) -> None:
    async def run() -> None:
        navidrome = Navidrome(own=PREVIOUS_RULE)
        store = await Store.open(tmp_path / "db")
        grouping = AlbumGrouping(navidrome, store)  # type: ignore[arg-type]
        await grouping.decide(fresh=True)
        navidrome.down = True
        assert await grouping.adding_refused() is not None
        assert grouping.decision.state == "unreachable"
        assert (await grouping.rule()).spec == PREVIOUS_RULE  # the last one known
        with pytest.raises(ValueError):
            await grouping.accept("admin", DEFAULT_RULE)
        navidrome.down = False
        assert await grouping.adding_refused() is None
        await store.close()

    anyio.run(run)


def test_a_kept_decision_is_reused_for_displays_not_for_additions(tmp_path: Path) -> None:
    async def run() -> None:
        navidrome = Navidrome(own=PREVIOUS_RULE)
        store = await Store.open(tmp_path / "db")
        grouping = AlbumGrouping(navidrome, store)  # type: ignore[arg-type]
        await grouping.decide()
        asked = len(navidrome.asked)
        await grouping.decide()
        await grouping.rule()
        assert len(navidrome.asked) == asked
        await grouping.adding_refused()
        assert len(navidrome.asked) == asked + 1
        await store.close()

    anyio.run(run)

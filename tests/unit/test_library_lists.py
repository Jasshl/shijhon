"""The Library page's lists: one read of their own, the search inside it, editions named from
Shijhon's own records, and the words for other editions that never hold a page up for
long."""

from __future__ import annotations

import time
import unicodedata
from collections.abc import AsyncIterator, Callable, Coroutine
from pathlib import Path
from typing import Any

import anyio
import pytest

from shijhon.dashboard import library
from shijhon.dashboard.library import PAGE, Describer, Selections, Shown, read
from shijhon.matching.normalize import fold
from shijhon.store import Store

pytestmark = pytest.mark.anyio
SCOPE = "demo.xx"


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[Store]:
    opened = await Store.open(tmp_path / "lists.db")
    try:
        yield opened
    finally:
        await opened.close()


async def seed(store: Store, filled: int, review: int, none: int, parts: int = 0) -> None:
    rows: list[tuple[str, str, str, str, str]] = []
    rows += [(f"f{n:04d}", "filled", f"Filled {n}", "Ana Brandt", "") for n in range(filled)]
    rows += [
        (
            f"r{n:04d}",
            "review",
            f"Review {n}",
            "Otto Vance",
            "the added songs did not join the album",
        )
        for n in range(review)
    ]
    rows += [(f"n{n:04d}", "none", f"Paper Boats {n}", "Ilse Marek", "") for n in range(none)]
    rows += [
        (f"p{n:04d}", "review", f"Filled {n} (Remastered)", "Ana Brandt",
         f"part of Ana Brandt - Filled {n} (album f{n:04d}): completed there")
        for n in range(parts)
    ]  # fmt: skip
    async with store.transaction() as conn:
        await conn.executemany(
            "INSERT INTO album_matches (album_id, scope, outcome, release_ref, title, artist,"
            " reason, checked_at) VALUES (?, ?, ?, 'demo:1', ?, ?, ?, 0)",
            [(a, SCOPE, outcome, title, artist, why) for a, outcome, title, artist, why in rows],
        )
        await conn.executemany(
            "INSERT INTO releases (ref, folder, album_id, owned_album_id, title, artist,"
            " album_tags, data, created_at) VALUES (?, ?, ?, ?, 't', 'a', '{}', ?, 0)",
            [(f"demo:{a}", f"folder/{a}", f"nd-{a}", a, RELEASE) for a, *_ in rows if a[0] == "f"],
        )


RELEASE = (
    '{"ref": {"catalog": "demo", "id": "r"}, "title": "Low Fences (Deluxe)",'
    ' "artist": "Ana Brandt", "kind": "album", "release_date": "2020", "tracks": []}'
)


async def test_the_lists_are_read_without_the_store_s_writer(store: Store) -> None:
    """A page's lists never wait for the store's writer (a library write, a stream's
    record): they are read in a transaction of their own."""
    await seed(store, filled=60, review=3, none=2, parts=2)
    async with store._lock:  # the writer busy
        with anyio.fail_after(5):
            lists = await read(store, SCOPE, pages={"completed": 2})
    # (Parts are not listed: they are shown with their albums.)
    assert [len(lists.rows[name]) for name in ("look", "completed", "notdone")] == [3, 60, 2]
    rows, total, page = library.completed_rows(lists, 2, {})
    assert (total, page, len(rows)) == (60, 2, PAGE)
    assert all(row.added for row in rows)


async def test_a_completed_album_is_named_from_its_own_records(store: Store) -> None:
    """A match recorded without the album's title and artist is listed under the names of
    the release it is completed from, not as an unknown album, and its edition is named
    from that release's saved data - no catalog is asked."""
    async with store.transaction() as conn:
        await conn.execute(
            "INSERT INTO album_matches (album_id, scope, outcome, release_ref, title, artist,"
            " checked_at) VALUES ('f1', ?, 'filled', 'demo:f1', '', '', 0)",
            [SCOPE],
        )
        await conn.execute(
            "INSERT INTO releases (ref, folder, album_id, owned_album_id, title, artist,"
            " album_tags, data, created_at) VALUES ('demo:f1', 'folder/f1', 'nd-f1', 'f1',"
            " 'Low Fences', 'Ana Brandt', '{}', ?, 0)",
            [RELEASE],
        )
    rows, total, _ = library.completed_rows(await read(store, SCOPE), 1, {})
    assert total == 1 and (rows[0].title, rows[0].artist) == ("Low Fences (Deluxe)", "Ana Brandt")
    assert rows[0].edition == "Low Fences (Deluxe), 2020" and rows[0].refs == ["demo:f1"]


async def test_parts_show_on_their_album_s_row(store: Store) -> None:
    await seed(store, filled=2, review=0, none=0, parts=1)
    rows, _, _ = library.completed_rows(await read(store, SCOPE), 1, {})
    assert rows[0].parts == ["Filled 0 (Remastered)"] and rows[1].parts == []
    assert await library.look_count(store, SCOPE) == 0


async def test_the_search_narrows_every_list_inside_the_read(store: Store) -> None:
    await seed(store, filled=30, review=2, none=4)
    lists = await read(store, SCOPE, "paper BOATS")
    assert [len(lists.rows[name]) for name in ("look", "completed", "notdone")] == [0, 0, 4]
    lists = await read(store, SCOPE, "ana")
    assert len(lists.rows["completed"]) == 30
    assert len(library.completed_rows(lists, 1, {})[0]) == PAGE
    assert lists.rows["notdone"] == []


async def test_only_albums_that_can_still_be_changed(store: Store) -> None:
    """The filter keeps the completed albums whose edition can still be changed: nothing
    added yet, or added songs nobody is known to have used. Who chose the edition does not
    matter; without the cleanup's usage records only albums nothing was added to are left."""
    await seed(store, filled=3, review=0, none=0)
    async with store.transaction() as conn:
        await conn.execute(
            "INSERT INTO album_matches (album_id, scope, outcome, release_ref, title, artist,"
            " picked, checked_at) VALUES ('d0001', ?, 'deferred', 'demo:d', 'Deferred',"
            " 'Ana Brandt', 'several plausible editions', 0)",
            [SCOPE],
        )
        await conn.execute(
            "UPDATE album_matches SET picked = 'several plausible editions'"
            " WHERE album_id = 'f0001'"
        )
        await conn.execute(
            "INSERT INTO seen_uses (release_ref, reason, seen_at) VALUES ('demo:f0001', ?, 0)",
            ["in a playlist"],
        )
    every = await read(store, SCOPE)
    assert [row["album_id"] for row in every.rows["completed"]] == [
        "d0001", "f0000", "f0001", "f0002"
    ]  # fmt: skip
    lists = await read(store, SCOPE, changeable_only=True)
    assert [row["album_id"] for row in lists.rows["completed"]] == ["d0001", "f0000", "f0002"]
    assert set(lists.shown("completed")) == {"d0001", "f0000", "f0002"}  # what a bulk acts on
    found = await read(store, SCOPE, "filled", changeable_only=True)
    assert [row["album_id"] for row in found.rows["completed"]] == ["f0000", "f0002"]
    blind = await read(store, SCOPE, changeable_only=True, can_take_out=False)
    assert [row["album_id"] for row in blind.rows["completed"]] == ["d0001"]
    # The fixed album's row names the use; who chose an edition is still said.
    uses = {"demo:f0001": ["used before (in a playlist)"]}
    rows, _, _ = library.completed_rows(every, 1, uses)
    fixed = next(row for row in rows if row.album_id == "f0001")
    assert fixed.how == "Shijhon chose it among several that fit."
    assert not library.changeable(fixed.added, fixed.uses, True)
    assert library.fixed_reason(fixed.uses) == "an added song was in a playlist"


@pytest.mark.parametrize(
    ("uses", "reason"),
    [
        (["streamed or downloaded"], "an added song was played or downloaded"),
        (["saved in a collection"], "an added song was saved in a collection"),
        (["an imported song"], "an added song has imported audio"),
        (["used before (favorited, in a playlist)"], "an added song was favorited"),
        (["used before (in a playlist once)"], "an added song was in a playlist"),
        (["used before (its album favorited or rated once)"], "its album was favorited or rated"),
        ([], "an added song was used"),
    ],
)
def test_a_fixed_edition_says_which_use_fixed_it(uses: list[str], reason: str) -> None:
    assert library.fixed_reason(uses) == reason


def test_what_can_still_be_changed() -> None:
    assert library.changeable(False, [], False)  # nothing added: always
    assert library.changeable(True, [], True)
    assert not library.changeable(True, ["streamed or downloaded"], True)
    assert not library.changeable(True, [], False)  # added, uses not visible


@pytest.mark.parametrize(
    "text",
    ["Into The Quiet Harbor", "AC/DC - Live!", "  tabs\tand\nlines ", "", "123 abc_DEF", "ÉMILE"],
)
def test_the_quick_fold_is_the_same_as_the_full_one(text: str) -> None:
    decomposed = unicodedata.normalize("NFKD", text)
    plain = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    assert fold(text) == "".join(ch for ch in plain.casefold() if ch.isalnum())
    words = [w for w in (fold(part) for part in text.split()) if w]
    assert library._searched(text) == " ".join(words)


def test_kept_lists_share_the_albums_shown_alike() -> None:
    selections = Selections()
    first = {f"a{n}": Shown(f"state{n}", "deferred") for n in range(3)}
    selections.issue("viewer", "completed", first)
    again = {f"a{n}": Shown(f"state{n}", "deferred") for n in range(3)} | {"b": Shown("s")}
    token = selections.issue("viewer", "completed", again)
    kept = selections._kept[token].albums
    assert list(kept) == ["a0", "a1", "a2", "b"]
    assert all(kept[a] is first[a] for a in first)  # one entry for both lists


class SlowCatalog:
    key = "demo"

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.asked: list[str] = []

    async def album(self, item: str) -> Any:
        self.asked.append(item)
        await anyio.sleep(self.seconds)
        raise LookupError(item)  # (remembered as not described; enough here)


async def test_a_short_wait_describes_the_rest_in_the_background() -> None:
    catalog = SlowCatalog(0.3)
    describer = Describer()
    async with anyio.create_task_group() as group:

        def spawn(work: Callable[[], Coroutine[Any, Any, None]]) -> bool:
            group.start_soon(work)
            return True

        started = time.monotonic()
        await describer.describe(catalog, ["demo:1", "demo:2"], wait=0.0, spawn=spawn)
        assert time.monotonic() - started < 0.25  # not waited for
        # Another page asking meanwhile waits for the same asking, never asks again.
        await describer.describe(catalog, ["demo:1"], wait=1.0, spawn=spawn)
        assert sorted(catalog.asked) == ["1", "2"]
    assert describer._known.keys() == {"demo:1", "demo:2"}
    assert describer._asking == {}

"""The Library page's data: the album matches' counts, the background check's progress,
what its readings of added releases' track lists led to, and the page's three lists -
the albums that need a look, the completed albums, and those not completed - with the
actions on them, which run in the background (adding or taking out songs waits for
Navidrome's scan) for one album, or one after another for many (``Batch``).

Everything is read from ``album_matches`` (one scope: the running catalog and region)
and done through ``Fills``' public methods; nothing here matches or fills by itself. A
search narrows every list to the albums whose title and artist hold each of its words
(letter case, accents and punctuation aside). No catalog is asked for the page's rows:
the edition an album is completed from is named from its saved plan or release; only the
other editions a row offers are described, within a short wait (``Describer``).

An action for many albums acts on what the page showed (``Selections``): each list of a
rendered page is kept on the server - its albums as searched, each with the state of its
match and its outcome - under a token the list's form carries. The rows a page shows and
that selection come from one read of the database (``read``). The form's submission names
the token, the worker checks every album against it under the action's own locks, and a
token starts one action only, within half an hour of its issue.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any

import anyio

from shijhon.catalog.model import release_from_data
from shijhon.fill.fills import (
    CHANGED,
    FILES_CHANGED,
    FILES_KEPT,
    GROUP_SETTLED,
    IN_LIBRARY,
    SPLIT,
    match_state,
)
from shijhon.matching.matcher import (
    DOUBLED,
    INCOMPLETE,
    NUMBERED_DIFFERENTLY,
    OTHER_TITLES,
    SEVERAL,
    UNNUMBERED,
)
from shijhon.matching.normalize import fold
from shijhon.placeholders.engine import known_uses_in
from shijhon.store import Store

PAGE = 25  # albums a page in each list
SEARCH_LENGTH = 100  # characters of a search that are read
_FILLED = "EXISTS (SELECT 1 FROM releases WHERE releases.owned_album_id = album_matches.album_id)"
# A completed album whose own files changed after songs were added to it.
_CHANGED_FILES = f"(outcome = 'review' AND reason = '{FILES_CHANGED}')"
_KEPT_FILES = f"(outcome = 'review' AND reason = '{FILES_KEPT}')"
# The page's lists, by the name forms and links use: which matches each one holds.
LISTS: dict[str, str] = {
    # Completing it would mix two albums, Navidrome kept its added songs apart, or its own
    # files changed after songs were added (a part of another album's release is shown on
    # that album's row instead).
    "look": f"outcome = 'review' AND reason NOT LIKE 'part of %'"
    f" AND (NOT {_FILLED} OR {_CHANGED_FILES}) AND NOT {_KEPT_FILES}",
    # Shown complete, its songs added or not (also one filled under another catalog).
    "completed": f"(outcome IN ('deferred', 'filled') OR {_FILLED})"
    f" AND NOT ({_CHANGED_FILES} OR {_KEPT_FILES})",
    # No release fits, the match failed (tried again by itself), or an administrator chose
    # not to complete it.
    "notdone": f"(outcome IN ('none', 'failed', 'kept') AND NOT {_FILLED}) OR {_KEPT_FILES}",
}
_ORDER = " ORDER BY artist COLLATE NOCASE, title COLLATE NOCASE, album_id"
DESCRIBE_SECONDS = 5.0  # a page's wait for the catalog to describe other editions
LISTS_DESCRIBE_SECONDS = 0.5  # ... the lists alone (a search as it is typed)
DESCRIBED_SECONDS = 86400.0
UNDESCRIBED_SECONDS = 900.0  # a release the catalog could not describe: asked again later
JOB_SHOWN_SECONDS = 900.0  # a finished action's notice
SELECTION_SECONDS = 1800.0  # how long a page's lists can be acted on as it showed them
# A list shown again unchanged keeps its token only while that has this much of its life
# left: a page just rendered is never handed one about to end.
SELECTION_REUSED_SECONDS = SELECTION_SECONDS / 2
SELECTIONS_KEPT = 30  # a viewer's lists kept at most (the oldest go first)

# The actions on one album, by the name forms and agents use, and the outcomes they are
# for. Each row offers the ones that fit it.
ACTIONS: dict[str, tuple[str, ...]] = {
    "change_edition": ("deferred", "filled"),
    "dont_complete": ("deferred", "filled", "review"),
    "check_again": ("none", "failed", "review"),
    "complete_again": ("kept",),
}
# The actions offered for a selection of each list's albums: none needs a choice per album.
BULK: dict[str, tuple[str, ...]] = {
    "look": ("check_again", "dont_complete"),
    "completed": ("dont_complete",),
    "notdone": ("check_again", "complete_again"),
}
# The progress title of an action for many albums ({} their number, as "3 albums").
_DOING = {
    "dont_complete": "Leaving {} with their own songs",
    "check_again": "Checking {} again",
    "complete_again": "Completing {} again",
}
BATCH_FAILURES = 50  # albums a batch names with what went wrong (the others are counted)

# Why an album needs a look: (the question, what to know, the row's action).
_LOOK: dict[str, tuple[str, str, str]] = {
    SPLIT: (
        "Navidrome kept the added songs apart from this album",
        "After its scan they formed an album of their own, so Shijhon took them out again."
        " Try again, or leave the album with only its own songs.",
        "check_again",
    ),
    GROUP_SETTLED: (
        "Another album of yours with this name has its own match",
        "Shijhon left this one as it is. Check it again to match the two together.",
        "check_again",
    ),
    FILES_CHANGED: (
        "Some original songs are missing",
        "Shijhon couldn't verify the track list. Check again after the next library scan.",
        "check_again",
    ),
}
# Why an album is not completed: (headline, sentence). Others are shown as they are.
_NOT_DONE: dict[str, tuple[str, str]] = {
    OTHER_TITLES: (
        "Found only on other albums",
        "Your songs are on releases with other titles, such as a compilation.",
    ),
    UNNUMBERED: (
        "Track numbers don't fit",
        "The catalog lists the release's tracks without numbers, in another order than your files.",
    ),
    DOUBLED: (
        "Track numbers don't fit",
        "The release has two tracks to add at the same disc and track number.",
    ),
    INCOMPLETE: (
        "The track list is incomplete",
        "The catalog's track list could not be read in full. Shijhon tries again by itself.",
    ),
}
_NO_RELEASE = re.compile(r"^no release has every owned track")
_PART = re.compile(r"^part of (?P<album>.+?) \(album (?P<id>[^)]*)\): ", re.DOTALL)
# Why an edition was picked, as a sentence.
_PICKED: dict[str, str] = {
    SEVERAL: "Shijhon chose it among several that fit.",
    NUMBERED_DIFFERENTLY: (
        "Shijhon chose it; it numbers its tracks differently from your files, and the added"
        " songs keep its numbers."
    ),
}


def is_part(reason: str) -> bool:
    """A part of another owned album's release: shown on that album's row."""
    return (reason or "").startswith("part of ")


def not_done(outcome: str, reason: str) -> tuple[str, str]:
    """(headline, sentence) of an album that is not completed."""
    if outcome == "review" and reason == FILES_KEPT:
        return "Kept as is", "Review again to choose what happens to the missing songs."
    if outcome == "kept":
        return "You chose not to complete it", "Its own songs are shown, and nothing is added."
    if outcome == "failed":
        if reason in _NOT_DONE:
            return _NOT_DONE[reason]
        return "The match failed", f"{_sentence(reason)} Shijhon tries again by itself."
    if reason in _NOT_DONE:
        return _NOT_DONE[reason]
    if not reason or _NO_RELEASE.match(reason):
        return "No matching release", "No catalog release has all the songs you own of it."
    return _sentence(reason).rstrip("."), ""


def _sentence(text: str) -> str:
    text = (text or "No reason given").strip()
    return text[0].upper() + text[1:] + ("" if text.endswith(".") else ".")


@dataclass
class Counts:
    completed: int = 0  # shown complete (with songs added or not)
    added: int = 0  # ... of them, with songs added
    complete: int = 0  # every song owned already
    look: int = 0  # need a look
    notdone: int = 0  # not completed (no match, failed, an administrator's choice)
    checked: int = 0  # every album with a match (parts included)


async def counts(store: Store, scope: str, library: set[str] | None) -> Counts:
    """The matches of the albums in the library (``library``: their IDs; None: unknown, all
    rows count), and albums filled under another catalog or region as completed with
    songs added."""
    async with store.snapshot() as conn:
        async with conn.execute(
            "SELECT album_id, outcome, reason FROM album_matches WHERE scope = ?", [scope]
        ) as cursor:
            rows = list(await cursor.fetchall())
        async with conn.execute(
            "SELECT owned_album_id FROM releases WHERE owned_album_id IS NOT NULL"
        ) as cursor:
            releases = {row[0] for row in await cursor.fetchall()}
    found = Counts()
    seen: set[str] = set()
    for album_id, outcome, reason in rows:
        if library is not None and album_id not in library:
            continue  # an album no longer in the library
        seen.add(album_id)
        found.checked += 1
        if outcome == "review" and reason == FILES_KEPT:
            found.notdone += 1
        elif album_id in releases and outcome == "review" and reason == FILES_CHANGED:
            found.look += 1
        elif album_id in releases:
            found.completed += 1
            found.added += 1
        elif outcome in ("deferred", "filled"):
            found.completed += 1
        elif outcome == "complete":
            found.complete += 1
        elif outcome == "review" and not is_part(reason):
            found.look += 1
        elif outcome in ("none", "failed", "kept"):
            found.notdone += 1
    for album_id in releases - seen:
        if library is None or album_id in library:
            found.checked += 1
            found.completed += 1
            found.added += 1
    return found


async def look_count(store: Store, scope: str) -> int:
    """How many albums need a look (the sidebar's count, an agent's status)."""
    row = await store.fetchone(
        f"SELECT COUNT(*) AS n FROM album_matches WHERE scope = ? AND {LISTS['look']}",  # noqa: S608
        [scope],
    )
    return int(row["n"]) if row else 0


@dataclass
class TrackLists:
    """The releases whose track lists the background check has read again, and what each
    one's latest reading led to, taken together. A release's next reading replaces its
    counts: these are no totals over a time."""

    releases: int = 0
    added: int = 0  # tracks added as placeholders
    updated: int = 0  # lengths corrected
    left: int = 0  # differences left as they are


async def track_lists(store: Store) -> TrackLists:
    row = await store.fetchone(
        "SELECT COUNT(*) AS releases, COALESCE(SUM(added), 0) AS added,"
        " COALESCE(SUM(updated), 0) AS updated, COALESCE(SUM(left_out), 0) AS left_out"
        " FROM release_refreshes WHERE outcome != 'failed'"
    )
    if row is None:
        return TrackLists()
    return TrackLists(*(int(row[key]) for key in row.keys()))  # noqa: SIM118 (a Row)


def search_words(text: str) -> list[str]:
    """A search's words as they are compared: folded (lower case, no accents, letters and
    digits only), and without those that fold to nothing (punctuation alone)."""
    return _words(text[:SEARCH_LENGTH])


def _words(text: str) -> list[str]:
    return [word for word in (fold(part) for part in text.split()) if word]


_NOT_WORD_ASCII = re.compile(r"[^a-z0-9\s]+")


def _searched(*texts: str) -> str:
    """An album's title and artist as a search reads them: their words folded like the
    search's, so a word is found inside a word and never across two."""
    text = " ".join(texts)
    if text.isascii():  # (the same as folding each word, several times faster)
        return " ".join(_NOT_WORD_ASCII.sub("", text.lower()).split())
    return " ".join(_words(text))


@dataclass(frozen=True, slots=True)
class Shown:
    """One album of a list as a page showed it: the state of its match then
    (``fills.match_state``) and its outcome."""

    state: str
    outcome: str = ""


@dataclass
class LookRow:
    album_id: str
    title: str
    artist: str
    owned: int
    question: str
    sentence: str
    action: str
    state: str  # the match's state as the page shows it
    changed_ref: str = ""
    missing: list[str] = field(default_factory=list)
    present: int | None = None
    snapshot: str = ""
    can_remove: bool = False


@dataclass
class CompletedRow:
    album_id: str
    title: str
    artist: str
    owned: int
    tracks: int
    edition: str  # the release it is completed from, named
    how: str  # whether Shijhon chose it among several, or an administrator did
    added: bool  # songs were added to the library
    uses: list[str]  # what Shijhon knows of their use (added songs only)
    refs: list[str]  # the release it is completed from, then the others its match listed
    parts: list[str]  # other albums of yours whose songs play in it
    state: str
    catalog_only: bool = False


@dataclass
class NotDoneRow:
    album_id: str
    title: str
    artist: str
    owned: int
    headline: str
    sentence: str
    action: str  # check_again | complete_again
    state: str


@dataclass
class Lists:
    """The page's lists as one read of the database found them (one read transaction):
    every album of each list, under the search, in the list's order (artist, then title).
    The rows a page shows and the selection its forms stand for (``Shown``) are both taken
    from this one read, so a token never stands for a match the page did not show."""

    rows: dict[str, list[Any]]
    # Of the rows the page shows: the plans and releases they are completed from, the
    # releases needing a look are in the library as, and the parts of each album.
    editions: dict[str, Any] = field(default_factory=dict)
    holders: dict[str, Any] = field(default_factory=dict)
    parts: dict[str, list[str]] = field(default_factory=dict)

    def page(self, name: str, number: int) -> tuple[list[Any], int, int]:
        """One page of a list's rows, the list's length, and the page shown (a page past
        the end shows the last one)."""
        rows = self.rows[name]
        number = _page_shown(number, len(rows))
        return rows[(number - 1) * PAGE : number * PAGE], len(rows), number

    def shown(self, name: str) -> dict[str, Shown]:
        """The albums of a list as they were read, for an action for many."""
        return {
            str(row["album_id"]): Shown(match_state(row, bool(row["filled"])), _outcome(row))
            for row in self.rows[name]
            if row["reason"] not in (FILES_CHANGED, FILES_KEPT) and not row["catalog_only"]
        }


def _outcome(row: Any) -> str:
    """The outcome a row's actions are for: a completed album whose files changed needs a
    look, whatever was added to it."""
    if row["filled"] and not (
        row["outcome"] == "review" and row["reason"] in (FILES_CHANGED, FILES_KEPT)
    ):
        return "filled"
    return str(row["outcome"])


def look_rows(lists: Lists, page: int) -> tuple[list[LookRow], int, int]:
    rows, total, page = lists.page("look", page)
    found = []
    for row in rows:
        reason = str(row["reason"] or "")
        if reason == IN_LIBRARY:
            question, sentence, action = _in_library(lists.holders.get(str(row["release_ref"])))
        elif reason in _LOOK:
            question, sentence, action = _LOOK[reason]
        else:
            question, sentence, action = _sentence(reason).rstrip("."), "", "check_again"
        found.append(
            LookRow(
                str(row["album_id"]),
                row["title"] or "Unknown album",
                row["artist"] or "Unknown artist",
                int(row["owned_songs"] or 0),
                question,
                sentence,
                action,
                match_state(row, bool(row["filled"])),
                changed_ref=str(row["release_ref"] or "")
                if reason == FILES_CHANGED and row["filled"]
                else "",
            )
        )
    return found, total, page


def look_question(reason: str) -> str:
    """The question of an album that needs a look, by its reason alone."""
    if reason == IN_LIBRARY:
        return "Its release is already in your library as another album"
    if reason in _LOOK:
        return _LOOK[reason][0]
    return _sentence(reason).rstrip(".")


def _in_library(holder: Any) -> tuple[str, str, str]:
    """The question of an album whose release is in the library as another album: one of
    the owner's albums completed from it, or a catalog album someone added."""
    if holder is not None and holder["owned"]:
        name = f"“{holder['title'] or 'another album'}”"
        return (
            "Another album of yours is completed from the same release",
            f"{name} uses the release that fits this album too, and a release completes one"
            f" album only. To complete this one instead, choose Don't complete for {name}"
            " first, then Check again here.",
            "dont_complete",
        )
    return (
        "The release is already in your library as a separate album",
        "Completing this one from it would show the same album twice, and the two can't be"
        " merged without changing song IDs.",
        "dont_complete",
    )


def completed_rows(
    lists: Lists, page: int, uses: dict[str, list[str]]
) -> tuple[list[CompletedRow], int, int]:
    """One page of the completed albums; ``uses``: what Shijhon knows of the use of the
    releases filling them, by release."""
    rows, total, page = lists.page("completed", page)
    found = []
    for row in rows:
        album_id = str(row["album_id"])
        edition = lists.editions.get(album_id)
        added = bool(row["filled"])
        reason = str(row["reason"] or "")
        if row["picked"]:
            how = _PICKED.get(str(row["picked"]), "Shijhon chose it among several that fit.")
        elif CHANGED in reason:
            how = "An administrator chose it."
        elif len(_refs(row, edition)) > 1:
            how = "The edition that fits your files best."
        else:
            how = "The only edition that fits."
        refs = _refs(row, edition)
        found.append(
            CompletedRow(
                album_id,
                row["title"] or (edition["title"] if edition else "") or "Unknown album",
                row["artist"] or (edition["artist"] if edition else "") or "Unknown artist",
                int(row["owned_songs"] or 0),
                int(row["release_tracks"] or 0) or (edition["tracks"] if edition else 0),
                edition["label"] if edition else "",
                how,
                added,
                uses.get(edition["ref"], []) if added and edition else [],
                refs,
                lists.parts.get(album_id, []),
                match_state(row, added),
                catalog_only=bool(row["catalog_only"]),
            )
        )
    return found, total, page


def changeable(added: bool, uses: list[str], can_take_out: bool) -> bool:
    """Whether a completed album's edition can still be changed, or the album left with
    its own songs: nothing is added yet, or nobody used what was (once someone has used
    an added song, the edition stays), as far as Shijhon can tell (without the cleanup's
    usage records it can't, for songs added)."""
    return not added or (not uses and can_take_out)


# A use Shijhon knows of, as the Library page says it: the edition is fixed because of it.
_USED = {
    "streamed or downloaded": "an added song was played or downloaded",
    "an imported song": "an added song has imported audio",
}


def fixed_reason(uses: list[str]) -> str:
    """Why a completed album's edition is fixed, short: the first use Shijhon knows of
    ("an added song was favorited"). A use an earlier check saw comes as "used before
    (favorited, in a playlist)"."""
    first = uses[0] if uses else ""
    if first.startswith("used before (") and first.endswith(")"):
        first = first[len("used before (") : -1].split(", ")[0]
    first = first.removesuffix(" once")
    if not first:
        return "an added song was used"
    if first in _USED:
        return _USED[first]
    if first.startswith("its album "):
        return f"its album was {first.removeprefix('its album ')}"
    return f"an added song was {first}"


def not_done_rows(lists: Lists, page: int) -> tuple[list[NotDoneRow], int, int]:
    rows, total, page = lists.page("notdone", page)
    found = []
    for row in rows:
        headline, sentence = not_done(str(row["outcome"]), str(row["reason"] or ""))
        found.append(
            NotDoneRow(
                str(row["album_id"]),
                row["title"] or f"Unknown album ({row['album_id']})",
                row["artist"] or "Unknown artist",
                int(row["owned_songs"] or 0),
                headline,
                sentence,
                "review_again"
                if row["reason"] == FILES_KEPT
                else ("complete_again" if row["outcome"] == "kept" else "check_again"),
                match_state(row, bool(row["filled"])),
            )
        )
    return found, total, page


def _page_shown(number: int, total: int) -> int:
    return min(max(1, number), max(1, -(-total // PAGE)))


def _refs(row: Any, edition: Any) -> list[str]:
    """The releases a match lists, the one it is completed from first."""
    first = (edition["ref"] if edition else None) or row["release_ref"]
    refs = [first] if first else []
    listed = [row["release_ref"], *(row["candidates"] or "").split(",")]
    return refs + [r for r in listed if r and r not in refs]


_COLUMNS = (
    "SELECT album_id, CASE WHEN outcome='review' THEN COALESCE(NULLIF(title,''),"  # noqa: S608
    " (SELECT title FROM releases WHERE ref=album_matches.release_ref)) ELSE title END AS title,"
    " CASE WHEN outcome='review' THEN COALESCE(NULLIF(artist,''),"
    " (SELECT artist FROM releases WHERE ref=album_matches.release_ref)) ELSE artist END AS artist,"
    " owned_songs, release_tracks, outcome, reason,"
    " candidates, release_ref, picked,"
    " CASE WHEN owned_songs=0 AND outcome='filled' THEN"
    " EXISTS (SELECT 1 FROM placeholders WHERE release_ref=album_matches.release_ref)"
    " AND NOT EXISTS (SELECT 1 FROM track_links WHERE release_ref=album_matches.release_ref"
    " AND owned=1) ELSE 0 END AS catalog_only,"
    f" {_FILLED} AS filled"
)
SEARCHED = "shijhon_searched"  # the search's SQL function: 1 when every word is found


def _found(title: str | None, artist: str | None, words: str) -> int:
    searched = _searched(title or "", artist or "")
    return int(all(word in searched for word in words.split()))


async def read(
    store: Store,
    scope: str,
    search: str = "",
    *,
    changeable_only: bool = False,
    can_take_out: bool = True,
    pages: dict[str, int] | None = None,
) -> Lists:
    """The page's lists in one read transaction - one state of the database -, narrowed by
    the search: every word is in the album's title or artist. ``changeable_only``: of the
    completed albums only those whose edition can still be changed (``changeable``, by the
    uses Shijhon knows of; ``can_take_out``: the cleanup's usage records are set up), the
    rows the page offers actions on. ``pages``: the
    page of each list the page shows, whose rows get the names of their editions (from the
    saved plans and releases: no catalog is asked), the albums their releases are in, and
    their parts. The search is tested inside SQLite, so the rows it leaves out are never
    handed over. No write, and no wait for the store's writer: the read has a connection of
    its own (``Store.snapshot``)."""
    words = search_words(search)
    searching, params = "", [scope]
    if words:  # (tested last: only for the rows of a list)
        searching = f" WHERE {SEARCHED}(title, artist, ?)"
        params.append(" ".join(words))
    found: dict[str, list[Any]] = {name: [] for name in LISTS}
    lists = Lists(found)
    async with store.snapshot() as conn:
        if words:
            await conn.create_function(SEARCHED, 3, _found, deterministic=True)
        for name, where in LISTS.items():
            async with conn.execute(
                f"SELECT * FROM ({_COLUMNS} FROM album_matches WHERE scope = ? AND ({where}))"  # noqa: S608
                f"{searching}" + _ORDER,
                params,
            ) as cursor:
                found[name] = list(await cursor.fetchall())
        if changeable_only:
            found["completed"] = await _changeable(conn, found["completed"], can_take_out)
        wanted = pages or {}
        shown = {name: lists.page(name, wanted.get(name, 1))[0] for name in LISTS}
        await _details(conn, scope, lists, shown)
    return lists


async def _changeable(conn: Any, rows: list[Any], can_take_out: bool) -> list[Any]:
    """The completed albums whose edition can still be changed: those nothing was added
    to, and those whose added songs Shijhon knows no use of (the release that filled the
    album, as ``_details`` names it: its newest)."""
    rows = [row for row in rows if not row["catalog_only"]]
    if not can_take_out:
        return [row for row in rows if not row["filled"]]
    filled = {str(row["album_id"]) for row in rows if row["filled"]}
    if not filled:
        return rows
    refs: dict[str, str] = {}
    async with conn.execute(
        "SELECT owned_album_id, ref FROM releases WHERE owned_album_id IS NOT NULL"
        " ORDER BY created_at"
    ) as cursor:
        for release in await cursor.fetchall():
            if str(release["owned_album_id"]) in filled:
                refs[str(release["owned_album_id"])] = str(release["ref"])
    used = await known_uses_in(conn, refs.values())
    return [
        row for row in rows if not row["filled"] or refs.get(str(row["album_id"]), "") not in used
    ]


async def _details(conn: Any, scope: str, lists: Lists, shown: dict[str, list[Any]]) -> None:
    """For the rows a page shows: the editions of the completed albums (their plan, or
    the release that filled them), what holds the releases of those that need a look, and
    the parts of each album."""
    completed = [str(row["album_id"]) for row in shown["completed"]]
    for album_id in completed:
        async with conn.execute(
            "SELECT ref, data, title, artist FROM releases WHERE owned_album_id = ?"
            " ORDER BY created_at DESC LIMIT 1",
            [album_id],
        ) as cursor:
            release = await cursor.fetchone()
        data: Any = None
        ref = ""
        if release is not None:
            data, ref = release["data"], str(release["ref"])
            # (Its own names, should its data not be readable.)
            lists.editions[album_id] = {
                "ref": ref,
                "label": str(release["title"] or ""),
                "title": str(release["title"] or ""),
                "artist": str(release["artist"] or ""),
                "tracks": 0,
            }
        else:
            async with conn.execute(
                "SELECT plan, release_ref FROM album_matches WHERE album_id = ? AND scope = ?",
                [album_id, scope],
            ) as cursor:
                match = await cursor.fetchone()
            if match is not None and match["plan"]:
                try:
                    data = json.dumps(json.loads(match["plan"]).get("release"))
                except (ValueError, AttributeError):
                    data = None
                ref = str(match["release_ref"] or "")
        edition = _edition(data, ref)
        if edition is not None:
            lists.editions[album_id] = edition
    for row in shown["look"]:
        ref = row["release_ref"]
        if row["reason"] != IN_LIBRARY or not ref:
            continue
        async with conn.execute(
            "SELECT r.title, r.owned_album_id, m.title AS owned_title FROM releases r"
            " LEFT JOIN album_matches m ON m.album_id = r.owned_album_id AND m.scope = ?"
            " WHERE r.ref = ?",
            [scope, ref],
        ) as cursor:
            holder = await cursor.fetchone()
        if holder is not None:
            lists.holders[str(ref)] = {
                "owned": holder["owned_album_id"] is not None,
                "title": holder["owned_title"] or holder["title"],
            }
    albums = {str(row["album_id"]) for name in ("completed", "notdone") for row in shown[name]}
    if albums:  # (one read of every part: their album is named in their reason)
        async with conn.execute(
            "SELECT title, reason FROM album_matches WHERE scope = ? AND outcome = 'review'"
            " AND reason LIKE 'part of %' ORDER BY title COLLATE NOCASE",
            [scope],
        ) as cursor:
            for part in await cursor.fetchall():
                found = _PART.match(str(part["reason"] or ""))
                if found is not None and found["id"] in albums:
                    lists.parts.setdefault(found["id"], []).append(str(part["title"] or "an album"))


def _edition(data: Any, ref: str) -> dict[str, Any] | None:
    """A release's names from its saved data (None: it cannot be read)."""
    if not data:
        return None
    try:
        release = release_from_data(json.loads(data))
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    return {
        "ref": ref or str(release.ref),
        "label": release_label(release),
        "title": release.title,
        "artist": release.artist,
        "tracks": len(release.tracks),
    }


def release_label(release: Any) -> str:
    """ "Deluxe edition, 2020, 18 songs (clean)"."""
    songs = len(release.tracks) or release.track_count or 0
    parts = [release.title]
    if release.year:
        parts.append(str(release.year))
    if songs:
        parts.append(f"{songs} song{'s' if songs != 1 else ''}")
    label = ", ".join(parts)
    if release.clean:
        label += " (clean)"
    elif release.explicit:
        label += " (explicit)"
    return label


class Describer:
    """Words for other editions, from the (cached) catalog, remembered for a day. A page
    waits at most a few seconds; what is not described by then is named by its ID, and is
    described in the background for the next view."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self._known: dict[str, tuple[float, str]] = {}
        self._asking: dict[str, anyio.Event] = {}  # releases being described now

    def label(self, ref: str) -> str | None:
        known = self._known.get(ref)
        return known[1] if known is not None and known[1] else None

    def remember(self, ref: str, label: str) -> None:
        """A release named from Shijhon's own records (its saved data)."""
        if ref and label:
            self._known[ref] = (self.clock(), label)

    async def describe(
        self,
        catalog: Any,
        refs: list[str],
        *,
        wait: float | None = None,
        spawn: Callable[[Callable[[], Coroutine[Any, Any, None]]], bool] | None = None,
    ) -> None:
        """Ask the catalog about the releases not described yet: two at a time (behind
        the listeners' requests at its rate), for ``DESCRIBE_SECONDS`` at most, a failure
        remembered for a quarter of an hour. Pass the background check's own cached catalog
        where there is one, so these answers do not push listeners' out of the shared
        cache. ``spawn``: the asking runs in the background and the caller waits ``wait``
        seconds for it (``DESCRIBE_SECONDS`` when None); a release being described for
        another page is not asked again, only waited for."""
        now = self.clock()
        wanted, under_way = [], []
        for ref in dict.fromkeys(refs):
            if (asking := self._asking.get(ref)) is not None:
                under_way.append(asking)
                continue
            known = self._known.get(ref)
            age = DESCRIBED_SECONDS if known is None or known[1] else UNDESCRIBED_SECONDS
            if known is None or now - known[0] > age:
                wanted.append(ref)
        if catalog is None or not (wanted or under_way):
            return
        limiter = anyio.Semaphore(2)

        async def one(ref: str) -> None:
            key, _, item = ref.partition(":")
            if key != getattr(catalog, "key", None) or not item:
                return
            async with limiter:
                try:
                    release = await catalog.album(item)
                except Exception:
                    self._known[ref] = (self.clock(), "")  # not asked again for a while
                    return
            self._known[ref] = (self.clock(), release_label(release))

        done = anyio.Event()

        async def run() -> None:
            try:
                with anyio.move_on_after(DESCRIBE_SECONDS):
                    async with anyio.create_task_group() as group:
                        for ref in wanted:
                            group.start_soon(one, ref)
            finally:
                for ref in wanted:
                    if self._asking.get(ref) is done:
                        del self._asking[ref]
                done.set()

        if wanted:
            if spawn is None:
                await run()
                return
            self._asking.update(dict.fromkeys(wanted, done))
            if not spawn(run):
                for ref in wanted:
                    self._asking.pop(ref, None)
                return
            under_way.append(done)
        with anyio.move_on_after(DESCRIBE_SECONDS if wait is None else wait):
            for event in under_way:
                await event.wait()


@dataclass
class Job:
    """An album action running in the background, or its result."""

    album_id: str
    title: str
    action: str  # change_edition | dont_complete | check_again | complete_again
    started: float
    done: float | None = None
    ok: bool = False
    message: str = ""
    changed: bool = False  # not done: the match was no longer as the page showed it
    checked: bool = False  # checked again, with a result recorded (completed or not)


@dataclass
class Batch:
    """One action for many albums, one album after another in the background. Stopping
    lets the album under way finish and leaves the others as they are: they stay in their
    list, and the action can be started for them again."""

    action: str  # dont_complete | check_again | complete_again
    albums: list[str]
    started: float
    name: str = ""  # the list its albums were shown in
    # Each album as the page showed it: acted on only while its match is still so.
    shown: dict[str, Shown] = field(default_factory=dict)
    done: int = 0  # albums the action was tried for
    ok: int = 0
    same: int = 0  # checked again with the result they had
    unfit: int = 0  # the action is not for these albums (another kind of row)
    changed: int = 0  # their match was no longer as the page showed it: left alone
    failed: list[str] = field(default_factory=list)  # what went wrong, an album each
    failures: int = 0
    current: str = ""  # the album under way
    stopping: bool = False
    finished: float | None = None
    stopped: str = ""  # why it ended before its last album

    @property
    def total(self) -> int:
        return len(self.albums)

    @property
    def headline(self) -> str:
        """The progress title: "Checking 3 albums again"."""
        albums = f"{self.total:,} album{'s' if self.total != 1 else ''}"
        return _DOING.get(self.action, "Working on {}").format(albums)

    def note(self, result: str, message: str = "") -> None:
        """One album's result: ``ok``, ``same``, ``unfit``, ``changed`` or ``failed``."""
        self.done += 1
        if result == "failed":
            self.failures += 1
            if len(self.failed) < BATCH_FAILURES:
                self.failed.append(message)
        else:
            setattr(self, result, getattr(self, result) + 1)

    def summary(self) -> str:
        """What the action did, once it ended (the failures are listed beside it)."""

        def albums(count: int) -> str:
            return f"{count} album{'s' if count != 1 else ''}"

        if self.action == "dont_complete":
            text = f"{self.ok} of {albums(self.total)} left with their own songs."
        elif self.action == "complete_again":
            text = f"{albums(self.done)} checked again: {self.ok} completed now"
            text += f", {self.same} not completed" if self.same else ""
            text += "."
        else:
            text = f"{albums(self.done)} checked again: {self.ok} completed now"
            if self.same:
                text += f", {self.same} stay{'s' if self.same == 1 else ''} as before"
            text += "."
        if self.unfit:
            one = self.unfit == 1
            text += f" {albums(self.unfit)} {'was' if one else 'were'} not for this action."
        if self.changed:
            one = self.changed == 1
            text += (
                f" {self.changed} {'has' if one else 'have'} changed since the page was loaded"
                f" and {'was' if one else 'were'} left as {'it is' if one else 'they are'}."
            )
        if self.stopped:
            left = self.total - self.done
            text += f" Stopped before the other {left}: {self.stopped}." if left else ""
        if self.failures:
            text += f" {self.failures} could not be done."
        return text


@dataclass
class Selection:
    """A list as one page showed it to one viewer: what an action for many albums of it
    may act on. Used once."""

    token: str
    viewer: str
    name: str
    albums: dict[str, Shown]
    digest: str
    issued: float
    used: bool = False


# Why a submitted selection starts nothing.
EXPIRED = "expired"
USED = "used"


@dataclass
class Selections:
    """The lists of the pages rendered lately, by token: each kept in memory until half an
    hour after it was issued - whatever is rendered meanwhile -, a bounded number for each
    viewer. A restart forgets them (the page is loaded again)."""

    clock: Callable[[], float] = time.time
    _kept: dict[str, Selection] = field(default_factory=dict)

    def issue(self, viewer: str, name: str, albums: dict[str, Shown]) -> str:
        """The token for this list as it is shown now. The same list shown again to the
        same viewer - a reload, the page's own refresh - is handed the token it has, while
        that was not used and is in the first half of its life: its life is not renewed,
        and a form already on screen stays good until its own half hour is over."""
        now = self.clock()
        self._prune(now)
        text = "\n".join(f"{album} {item.state} {item.outcome}" for album, item in albums.items())
        digest = hashlib.sha256(text.encode()).hexdigest()
        for kept in self._kept.values():
            if (kept.viewer, kept.name, kept.digest, kept.used) == (
                viewer,
                name,
                digest,
                False,
            ) and now - kept.issued < SELECTION_REUSED_SECONDS:
                return kept.token
        # An album shown as the viewer's last selection of the list showed it shares its
        # entry with that one: kept lists of a large library hold each such album once.
        last = max(
            (s for s in self._kept.values() if (s.viewer, s.name) == (viewer, name)),
            key=lambda s: s.issued,
            default=None,
        )
        if last is not None:
            before = last.albums
            albums = {
                album: same if (same := before.get(album)) == item else item
                for album, item in albums.items()
            }
        token = secrets.token_urlsafe(18)
        self._kept[token] = Selection(token, viewer, name, albums, digest, now)
        mine = sorted(
            (s for s in self._kept.values() if s.viewer == viewer), key=lambda s: s.issued
        )
        for old in mine[: max(0, len(mine) - SELECTIONS_KEPT)]:
            del self._kept[old.token]
        return token

    def find(self, viewer: str, name: str, token: str) -> Selection | str:
        """The viewer's selection of that list, or why it starts nothing: ``EXPIRED`` (not
        known: too old, another viewer's, another list's) or ``USED``."""
        self._prune(self.clock())
        kept = self._kept.get(token)
        if kept is None or (kept.viewer, kept.name) != (viewer, name):
            return EXPIRED
        return USED if kept.used else kept

    def _prune(self, now: float) -> None:
        for token in [t for t, s in self._kept.items() if now - s.issued > SELECTION_SECONDS]:
            del self._kept[token]


@dataclass
class Jobs:
    clock: Callable[[], float] = time.time
    batch: Batch | None = None  # the last action for many albums (running, or its result)
    selections: Selections = field(default_factory=Selections)
    _jobs: dict[str, Job] = field(default_factory=dict)
    _shown: dict[str, set[int]] = field(default_factory=dict)  # viewer -> jobs shown
    _one_write: anyio.Lock | None = None

    @property
    def one_write(self) -> anyio.Lock:
        """Actions that write the library run one at a time (made in the event loop, on
        first use)."""
        if self._one_write is None:
            self._one_write = anyio.Lock()
        return self._one_write

    def running(self, album_id: str) -> Job | None:
        job = self._jobs.get(album_id)
        return job if job is not None and job.done is None else None

    def any_running(self) -> bool:
        return any(job.done is None for job in self._jobs.values())

    def latest(self, album_id: str) -> Job | None:
        """The album's last action: running, or its result while it is remembered."""
        return self._jobs.get(album_id)

    def start(self, album_id: str, title: str, action: str) -> Job:
        job = Job(album_id, title, action, self.clock())
        self._jobs[album_id] = job
        return job

    def claim(self, album_id: str, title: str, action: str) -> Job | None:
        """Start an action unless one is running for the album (no await in between)."""
        if self.running(album_id) is not None:
            return None
        return self.start(album_id, title, action)

    def drop(self, job: Job) -> None:
        """An action answered on the page itself: nothing to show later."""
        if self._jobs.get(job.album_id) is job:
            del self._jobs[job.album_id]

    def finish(self, job: Job, *, ok: bool, message: str) -> None:
        job.done, job.ok, job.message = self.clock(), ok, message

    def begin(self, action: str, selection: Selection, albums: list[str]) -> Batch | None:
        """Start an action for albums of a selection unless one is running (no await in
        between): the selection is used up by it."""
        if self.batch is not None and self.batch.finished is None:
            return None
        selection.used = True
        self.batch = Batch(action, albums, self.clock(), selection.name, selection.albums)
        return self.batch

    def shown_batch(self) -> Batch | None:
        """The action for many albums to show: running, or finished in the last quarter of
        an hour."""
        batch = self.batch
        if batch is None or batch.finished is None:
            return batch
        if self.clock() - batch.finished > JOB_SHOWN_SECONDS:
            self.batch = None
        return self.batch

    def recent(self, viewer: str = "") -> list[Job]:
        """Finished in the last quarter of an hour and not shown to this viewer yet, newest
        first; older ones forgotten."""
        now = self.clock()
        for album_id in [
            a
            for a, j in self._jobs.items()
            if j.done is not None and now - j.done > JOB_SHOWN_SECONDS
        ]:
            del self._jobs[album_id]
        live = {id(j) for j in self._jobs.values()}
        shown = self._shown.setdefault(viewer, set()) & live  # forget what is gone
        done = [j for j in self._jobs.values() if j.done is not None and id(j) not in shown]
        shown.update(id(j) for j in done)
        self._shown[viewer] = shown
        if len(self._shown) > 100:
            self._shown = {viewer: shown}
        return sorted(done, key=lambda j: j.done or 0, reverse=True)


@dataclass
class Settled:
    """What one album action did (``Dashboard.settle_album``): the page's notice and, for
    an agent, the same as a state."""

    words: str
    tone: str = "info"  # info | ok | error
    # gone | invalid | refused | busy | resting | done | started | stopping
    state: str = "invalid"
    job: Job | None = None  # the background action it started


async def library_albums(navidrome: Any, store: Store) -> set[str] | None:
    """The owned albums in the library (IDs): Navidrome's albums less those only the
    catalog made. None when Navidrome cannot be asked."""
    try:
        with anyio.fail_after(10):
            albums = await navidrome.album_counts()
    except Exception:
        return None
    rows = await store.fetchall("SELECT album_id FROM releases WHERE owned_album_id IS NULL")
    catalog_only = {row["album_id"] for row in rows}
    return {album_id for album_id, *_ in albums if album_id not in catalog_only}

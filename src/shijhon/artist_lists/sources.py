"""Where a joined artist text's list of artists comes from, most reliable first.

1. ``link``: the catalog item linked to the song (``track_links``, the release Shijhon
   recorded): the names the catalog lists for the track - or for its album, when the track
   is credited as its album with none of its own -, else the names of the artist items it
   lists, asked of the catalog (not while the catalog is skipped for the pass; its failure
   counts toward that, as its other lookups' do).
2. ``isrc``: the configured catalog's songs of the song's ISRC (``catalog_isrc``), those of
   the catalogs asked for artist lists only (``[catalog] artist_lists_catalogs``, built by
   ``catalog.setup.artist_list_catalogs``: ``<kind>_isrc``), and those of every add-on that
   is a catalog only (``isrc``; an add-on that delivers audio is never asked), those whose
   answers list their artists (a catalog's own
   ``artists`` list; a credit split on "feat." is not one).
3. ``search``: only when none gave a list: the songs those catalogs find by title and
   artist (``catalog_search``, ``<kind>_search``, ``search``) that are the song by
   Shijhon's add-on matching rules (title, artist, length within 3 seconds, version;
   ``delivery/addon.mismatches``), a few of them, each asked for again when the search did
   not list its artists.

A list counts only when it is exactly the song's text (``names.listed``). The link and the
ISRC are both asked: two lists that both count but differ - from two sources, or two songs
of one - are ambiguous, and nothing is written; so is a song that a catalog names as one
artist whose name is the whole text (a band such as "Salt, Ash & Ember"). When a catalog
could not be asked, the song is asked about again later (``Unavailable``), also when an
add-on gave a list: the one that failed might differ. Only the linked catalog item's list
counts whatever an add-on or another catalog that failed would have said, and so does the
configured catalog's own ISRC or search list (an answering source with another list, or the
one-artist veto, still makes it ambiguous); a failure of the configured catalog leaves
a song without a linked list a later question. A list of another catalog (one asked for
artist lists only) waits for every source, like an add-on's.

Bands and credits (owner, 2026-12-04): when only the configured catalog names one artist
with the whole text ("Kyle Dixon & Michael Stein") and MusicBrainz (``OVERRIDING``, when it
is one of the catalogs asked for artist lists only; it keeps a real duo such as "Simon &
Garfunkel" one artist) lists separate artists that are exactly the text, that list counts:
the configured catalog's veto gives way to it. Another such catalog's list does not, a veto
of an add-on or of MusicBrainz itself still holds, and an add-on's list alone never
overrides one. MusicBrainz is then searched as well when its ISRC gave nothing (also when
an add-on gave a list): a song of the same title, artist and length.

An album's list (``album``) comes from the album's own releases - those Shijhon filled into
it or matched with it, the plan it is shown complete with included (``album_releases``) -:
the album artists the catalog lists for them, else the names of their artist items, by the
same rules (exactly the album's text, the one-artist veto, the override above with
MusicBrainz's albums of the same title and version whose songs are the album's, in order,
each the same recording by its title and length). A release that credits other
artists than the album's text holds the album.

The catalogs of a song are asked at the same time (``AT_ONCE`` at most, each at its own
pace and limits; the configured catalog and the others are given at the library pass's
pace, ``app.py``), and their lists are taken in their order (the configured catalog, the
others in the setting's order, the add-ons in theirs) whatever answered first. A catalog
or an add-on that failed ``SKIP_AFTER`` times in a row is not asked again for the rest of
a pass (``Skips``; logged once). From then on it counts as absent, neither failed nor
answered: the lists of the sources that did answer count among themselves by the rules
above (a list that differs or the one-artist veto still makes the song ambiguous), so one
catalog that is down does not make every later song of the pass a later question (a
song that gets no list is one, though: the skipped source might have one). A source that
fails for one song and is not skipped (yet) still makes it one. Any error of a
catalog counts as its failure, not only a ``CatalogError``.
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

import anyio

from shijhon.artist_lists.names import listed_in_any_order as listed
from shijhon.artist_lists.names import one_of
from shijhon.catalog.base import ALBUMS, TRACKS, Catalog, CatalogError
from shijhon.catalog.base import scope as catalog_scope
from shijhon.catalog.base import search as search_only
from shijhon.catalog.model import CatalogRef, CatalogRelease, CatalogTrack, release_from_data
from shijhon.delivery.addon import Found, Wanted, mismatches
from shijhon.matching.normalize import close_duration, core_title, credit_names, fold, recording_key
from shijhon.store import Store

log = logging.getLogger(__name__)

CANDIDATES = 3  # search results asked for again, at most, in each catalog
ISRCS = 2  # of a song's ISRCs, at most
AT_ONCE = 4  # catalogs asked at the same time for one song
MAIN = "the catalog"  # the configured catalog among the sources asked (``Skips`` too)
_MAIN_SOURCES = frozenset({"link", "catalog_isrc", "catalog_search"})
SKIP_AFTER = 2  # failures in a row after which a source is skipped for the rest of a pass


def other(kind: str) -> str:
    """The name of a catalog asked for artist lists only, by its adapter's kind."""
    return f"the {kind} catalog"


# The one catalog for artist lists whose separate artists may override the configured
# catalog's one artist (the owner, 2026-12-04): its credits name each artist of a song.
OVERRIDING = "musicbrainz"
# How far apart two songs' lengths may be and still be the same recording.
SAME_LENGTH_MS = 5000


@dataclass
class Skips:
    """The catalogs and add-ons a pass (or a publication batch) asks no more: those that
    failed ``SKIP_AFTER`` times in a row."""

    failures: Counter[str] = field(default_factory=Counter)
    skipped: dict[str, str] = field(default_factory=dict)
    addons: set[str] = field(default_factory=set)  # those of ``skipped`` that are add-ons
    reasons: dict[str, str] = field(default_factory=dict)  # each one's last failure
    # Releases asked of a catalog in this pass, by ref (None: it has none): both passes
    # and every album of the pass share them.
    releases: dict[str, CatalogRelease | None] = field(default_factory=dict)

    def skips(self, name: str) -> bool:
        return name in self.skipped

    def answered(self, name: str) -> None:
        self.failures[name] = 0

    def failed(self, name: str, reason: str, *, addon: bool = True) -> None:
        self.failures[name] += 1
        self.reasons[name] = reason
        if self.failures[name] >= SKIP_AFTER and name not in self.skipped:
            self.skipped[name] = reason
            if addon:
                self.addons.add(name)
            shown = f"add-on {name}" if addon else name
            log.info("artist lists: %s skipped for this pass: %s", shown, reason)


@dataclass
class AlbumEvidence:
    """An album's own releases (``Sources.album_releases``)."""

    releases: list[CatalogRelease] = field(default_factory=list)
    refs: list[str] = field(default_factory=list)  # every release it is decided by
    recorded: list[str] = field(default_factory=list)  # those with a row of their own
    missing: str = ""  # a release the catalog could not give now: why


# The releases the background check matched with an album as filled or complete, or as
# the plan it is shown complete with.
_MATCHED = (
    "SELECT album_id, release_ref, outcome FROM album_matches WHERE scope = ?"
    " AND release_ref IS NOT NULL AND (outcome IN ('filled', 'complete')"
    " OR (outcome = 'deferred' AND plan IS NOT NULL)) ORDER BY release_ref"
)


class AddonCatalogList(Protocol):
    async def catalogs(self, *, catalog_only: bool = ...) -> Sequence[tuple[str, Catalog]]: ...


@dataclass(frozen=True)
class Asked:
    """A catalog asked for a song's list."""

    name: str  # ``MAIN``, ``other(kind)``, or the add-on's name (``Skips``, vetoes)
    catalog: Catalog
    prefix: str = ""  # its lists' source: "catalog_", "<kind>_", or "" for an add-on

    @property
    def addon(self) -> bool:
        return not self.prefix


@dataclass(frozen=True)
class Subject:
    """A song whose file names several artists in one text."""

    song_id: str
    artist: str  # the joined text
    title: str = ""
    duration_ms: int = 0
    isrcs: tuple[str, ...] = ()


@dataclass(frozen=True)
class Resolution:
    state: str  # "resolved", "unresolved" or "ambiguous"
    names: tuple[str, ...] = ()  # the file's spelling of each artist
    source: str = ""
    vetoed_by: tuple[str, ...] = ()  # who named one artist with the whole text


class Unavailable(Exception):
    """A catalog could not be asked, and what the others said does not settle it: asked
    again later. ``answered``: another source did answer (one add-on down, not all);
    ``failed``: who failed, and how ("<name>: <reason>"), for the record."""

    def __init__(self, reason: str, *, answered: bool = False, failed: Sequence[str] = ()) -> None:
        super().__init__(reason)
        self.answered = answered
        self.failed = tuple(failed)


def _named(names: Sequence[str]) -> tuple[str, ...] | None:
    """A catalog's own list of names (none left unnamed): several, or the one artist of
    the song (which may veto a split)."""
    names = tuple(n for n in names)
    return names if names and all(n.strip() for n in names) else None


def _one_artist(text: str, names: Sequence[str]) -> bool:
    """Whether a catalog names the song's one artist with the whole text."""
    return len(names) == 1 and fold(names[0]) == fold(text) and bool(fold(text))


class Sources:
    def __init__(
        self,
        store: Store,
        catalog: Catalog | None,
        addons: AddonCatalogList | None,
        others: Sequence[tuple[str, Catalog]] = (),
    ) -> None:
        """``others``: the catalogs asked for artist lists only, by their adapters' kinds
        (``[catalog] artist_lists_catalogs``), in the setting's order."""
        self.store = store
        self.catalog = catalog
        self.addons = addons
        self.others = [Asked(other(kind), built, f"{kind}_") for kind, built in others]
        self.overriding = [a for a in self.others if a.name == other(OVERRIDING)]
        # The release an album's validated fill plan saved (``Fills.planned_release``; set
        # by the application when filling is on).
        self.planned: Callable[[str], Awaitable[CatalogRelease | None]] | None = None

    async def resolve(
        self, subject: Subject, *, link: bool = True, skips: Skips | None = None
    ) -> Resolution:
        """The song's list (module docstring). ``link``: also the linked catalog item;
        ``skips``: the pass's catalogs and add-ons asked no more (one of its own when not
        given)."""
        skips = skips if skips is not None else Skips()
        counted: dict[tuple[str, ...], str] = {}
        by_other: set[tuple[str, ...]] = set()  # (lists a catalog for artist lists gave)
        main_failed = other_failed = answered = False
        vetoes: list[str] = []
        main_item = Asked(MAIN, self.catalog) if self.catalog is not None else None
        overriding = {asked.name for asked in self.overriding}

        def count(kind: str, lists: Sequence[tuple[Asked | None, tuple[str, ...]]]) -> None:
            for who, names in lists:
                name = who.name if who is not None else MAIN
                if _one_artist(subject.artist, names):
                    if name not in vetoes:
                        vetoes.append(name)
                    continue
                spelled = listed(subject.artist, names)
                if spelled is not None:
                    prefix = who.prefix if who is not None else ""
                    counted.setdefault(tuple(spelled), prefix + kind)
                    if name in overriding:
                        by_other.add(tuple(spelled))

        failures: list[str] = []

        def heard(failed: Sequence[str], answer: bool) -> None:
            nonlocal main_failed, other_failed, answered
            main_failed = main_failed or MAIN in failed
            other_failed = other_failed or any(name != MAIN for name in failed)
            answered = answered or answer
            failures.extend(name for name in failed if name not in failures)

        def told() -> list[str]:
            named = failures or list(skips.skipped)
            return [f"{name}: {skips.reasons.get(name, '')}" for name in named]

        if link:
            try:
                found = await self.linked(subject, skips)
                count("link", [(main_item, names) for names in found])
                answered = bool(found)  # (a song without a linked item: no answer)
            except CatalogError as exc:
                log.info("artist lists: the catalog was not asked now: %s", exc.reason)
                skips.failed(MAIN, exc.reason, addon=False)
                main_failed = not skips.skips(MAIN)  # (skipped for the pass: absent)
                if main_failed:
                    failures.append(MAIN)
        lists, failed, answer = await self.by_isrc(subject, skips)
        count("isrc", lists)
        heard(failed, answer)
        if not counted and not vetoes:
            lists, failed, answer = await self.searched(subject, skips)
            count("search", lists)
            heard(failed, answer)
        elif vetoes == [MAIN] and self.overriding and not by_other:
            # (Only the configured catalog names one artist: MusicBrainz may still list
            # separate ones, by a song of its title, artist and length - also when an
            # add-on gave a list, which alone never overrides it.)
            lists, failed, answer = await self.searched(subject, skips, others_only=True)
            count("search", lists)
            heard(failed, answer)
        if vetoes and not (vetoes == [MAIN] and len(counted) == 1 and by_other == set(counted)):
            return Resolution("ambiguous", source="one_artist", vetoed_by=tuple(vetoes))
        if len(counted) > 1:
            return Resolution("ambiguous", source="lists_differ")
        source = next(iter(counted.values()), "")
        # The linked item's list counts whatever a failed source would have said, and the
        # configured catalog's own whatever a failed add-on or other catalog would have; an
        # add-on's or another catalog's list waits for every source.
        if source != "link" and (main_failed or (other_failed and source not in _MAIN_SOURCES)):
            raise Unavailable("a catalog could not be asked", answered=answered, failed=told())
        consulted = bool(subject.isrcs) or (bool(subject.title) and subject.duration_ms > 0)
        if not counted and skips.skipped and consulted:
            # (No list among those that answered, and a skipped one might have one.)
            raise Unavailable(
                "a catalog is skipped for this pass", answered=answered, failed=told()
            )
        if counted:
            names, source = next(iter(counted.items()))
            return Resolution("resolved", names, source)
        return Resolution("unresolved")

    # --- 1. the linked catalog item -----------------------------------------------------

    async def linked(self, subject: Subject, skips: Skips | None = None) -> list[tuple[str, ...]]:
        """The lists of the catalog items linked to the song: those recorded, and those
        asked of the catalog by their artist items - unless it is skipped for the pass."""
        rows = await self.store.fetchall(
            "SELECT l.track_ref, r.data FROM track_links l JOIN releases r"
            " ON r.ref = l.release_ref WHERE l.song_id = ?",
            [subject.song_id],
        )
        found: list[tuple[str, ...]] = []
        for row in rows:
            try:
                release = release_from_data(json.loads(row["data"]))
            except (ValueError, KeyError, TypeError):
                continue
            track = next((t for t in release.tracks if str(t.ref) == row["track_ref"]), None)
            if track is None:
                continue
            names = await self._names_of(track, release, skips)
            if names is not None:
                found.append(names)
        return found

    async def _names_of(
        self, track: CatalogTrack, release: CatalogRelease, skips: Skips | None = None
    ) -> tuple[str, ...] | None:
        """The track's names as the catalog lists them, else its artist items' names;
        a track credited as its album with none of its own: the album's."""
        credits: list[tuple[tuple[str, ...], tuple[CatalogRef, ...]]] = [
            (track.artists, track.artist_refs)
        ]
        if not track.artists and not track.artist_refs and track.artist == release.artist:
            credits.append((release.artists, release.artist_refs))
        for names, refs in credits:
            if names:
                return _named(names)
            if refs:
                return await self._items(refs, skips)
        return None

    async def _items(
        self, refs: Sequence[CatalogRef], skips: Skips | None = None
    ) -> tuple[str, ...] | None:
        if self.catalog is None or any(r.catalog != self.catalog.key for r in refs):
            return None
        if skips is not None and skips.skips(MAIN):
            return None  # (not asked again in this pass)
        names = []
        for ref in refs:
            try:
                names.append((await self.catalog.artist(ref.id)).name)
            except CatalogError as exc:
                if exc.kind == "not_found":
                    return None
                raise
        return _named(names)

    async def _catalogs(self) -> list[Asked]:
        """The configured catalog, the others asked for artist lists, and the catalogs of
        the add-ons that are a catalog only, in that order. An add-on that delivers audio is
        never asked: its search can reach a service that acts on it (a bot, a download)."""
        main = [Asked(MAIN, self.catalog, "catalog_")] if self.catalog is not None else []
        addons = await self.addons.catalogs(catalog_only=True) if self.addons is not None else ()
        return [*main, *self.others, *(Asked(name, built) for name, built in addons)]

    async def _each(
        self,
        skips: Skips,
        ask: Callable[[Catalog], Awaitable[list[tuple[str, ...]]]],
        *,
        others_only: bool = False,
    ) -> tuple[list[tuple[Asked, tuple[str, ...]]], list[str], bool]:
        """``ask`` of each catalog (``_catalogs``; ``others_only``: only the one that may
        override the configured catalog's one artist, ``OVERRIDING``) not skipped,
        ``AT_ONCE`` at a time; the lists in that order, each with its catalog. Returns
        them, the names of those that failed and are not skipped for the pass (module
        docstring), whether one answered."""
        catalogs = list(self.overriding) if others_only else await self._catalogs()
        answers: list[list[tuple[str, ...]] | None] = [None] * len(catalogs)
        limit = anyio.CapacityLimiter(AT_ONCE)

        async def one(index: int, asked: Asked) -> None:
            async with limit:
                try:
                    answers[index] = await ask(asked.catalog)
                except CatalogError as exc:
                    log.debug("artist lists: %s not asked now: %s", asked.name, exc.reason)
                    skips.failed(asked.name, exc.reason, addon=asked.addon)
                    return
                except Exception as exc:
                    # (Outside the catalog contract, or a bug reading its answer: that
                    # catalog failed, not the pass.)
                    log.warning("artist lists: %s failed", asked.name, exc_info=True)
                    skips.failed(asked.name, type(exc).__name__, addon=asked.addon)
                    return
            skips.answered(asked.name)

        async with anyio.create_task_group() as group:
            for index, asked in enumerate(catalogs):
                if not skips.skips(asked.name):
                    group.start_soon(one, index, asked)
        found = [
            (asked, names)
            for asked, answer in zip(catalogs, answers, strict=True)
            if answer
            for names in answer
        ]
        failed = [
            a.name
            for a, answer in zip(catalogs, answers, strict=True)
            if answer is None and not skips.skips(a.name)  # (skipped: absent)
        ]
        return found, failed, any(answer is not None for answer in answers)

    # --- 2. the ISRC in the catalogs ----------------------------------------------------

    async def by_isrc(
        self, subject: Subject, skips: Skips | None = None
    ) -> tuple[list[tuple[Asked, tuple[str, ...]]], list[str], bool]:
        """The lists found (with their sources' names), the sources that failed, whether
        one answered."""
        if not subject.isrcs:
            return [], [], False

        async def ask(catalog: Catalog) -> list[tuple[str, ...]]:
            found: list[tuple[str, ...]] = []
            for isrc in subject.isrcs[:ISRCS]:
                tracks = await catalog.songs_by_isrc(isrc)
                found += [names for t in tracks if (names := _named(t.artists))]
            return found

        return await self._each(skips if skips is not None else Skips(), ask)

    # --- 3. a search in the catalogs ----------------------------------------------------

    async def searched(
        self, subject: Subject, skips: Skips | None = None, *, others_only: bool = False
    ) -> tuple[list[tuple[Asked, tuple[str, ...]]], list[str], bool]:
        """The lists found (with their sources' names), the sources that failed, whether
        one answered (``others_only``: of the one that may override, ``OVERRIDING``)."""
        if not subject.title or subject.duration_ms <= 0:
            return [], [], False
        wanted = Wanted(
            isrc=subject.isrcs[0] if subject.isrcs else None,
            title=subject.title,
            artist=subject.artist,
            duration_ms=subject.duration_ms,
        )
        first = (credit_names(subject.artist) or [subject.artist])[0]
        term = f"{core_title(subject.title)} {first}".strip()

        async def ask(catalog: Catalog) -> list[tuple[str, ...]]:
            found: list[tuple[str, ...]] = []
            try:
                results = await search_only(catalog, term, 10, TRACKS)
                same = [t for t in results.songs if not mismatches(_found(t), wanted)]
                for track in same[:CANDIDATES]:
                    names = _named(track.artists)
                    if names is None:
                        names = _named((await catalog.song(track.ref.id)).artists)
                    if names is not None:
                        found.append(names)
            except CatalogError as exc:
                if exc.kind != "not_found":
                    raise
            return found

        return await self._each(
            skips if skips is not None else Skips(), ask, others_only=others_only
        )

    # --- an album's list ------------------------------------------------------------

    async def album_refs(self) -> dict[str, list[str]]:
        """Every album's releases (``album_releases`` without asking anything): album ID ->
        sorted refs. Two small queries a pass: an album whose releases changed since it was
        decided is looked at again at once."""
        rows = await self.store.fetchall(
            "SELECT ref, album_id, owned_album_id FROM releases WHERE removing_at IS NULL"
        )
        found: dict[str, set[str]] = {}
        for row in rows:
            for album_id in {row["album_id"], row["owned_album_id"]} - {None, ""}:
                found.setdefault(str(album_id), set()).add(str(row["ref"]))
        if self.catalog is not None:
            for row in await self.store.fetchall(_MATCHED, [catalog_scope(self.catalog)]):
                found.setdefault(str(row["album_id"]), set()).add(str(row["release_ref"]))
        return {album_id: sorted(refs) for album_id, refs in found.items()}

    async def album_releases(self, album_id: str, skips: Skips | None = None) -> AlbumEvidence:
        """The album's own releases: those Shijhon recorded for it (filled into it, or a
        catalog album it added), and those the background check matched with it as filled
        or complete, or as the validated plan it is shown complete with (``planned``), in
        the configured catalog - asked of it when not recorded, at its background pace, once
        a pass (``skips``). One the catalog cannot give now (failed, or skipped for the
        pass) is ``missing``: the album waits, the others go on."""
        skips = skips if skips is not None else Skips()
        rows = await self.store.fetchall(
            "SELECT ref, data FROM releases WHERE (album_id = ? OR owned_album_id = ?)"
            " AND removing_at IS NULL ORDER BY ref",
            [album_id, album_id],
        )
        found: dict[str, CatalogRelease] = {}
        evidence = AlbumEvidence()
        for row in rows:
            evidence.recorded.append(str(row["ref"]))
            try:
                found[str(row["ref"])] = release_from_data(json.loads(row["data"]))
            except (ValueError, KeyError, TypeError):
                continue
        refs = set(evidence.recorded)
        if self.catalog is not None:
            matched = await self.store.fetchall(
                _MATCHED.replace("WHERE", "WHERE album_id = ? AND", 1),
                [album_id, catalog_scope(self.catalog)],
            )
            planned = None
            for row in matched:
                ref = str(row["release_ref"])
                refs.add(ref)
                catalog, _, ident = ref.partition(":")
                if ref in found or catalog != self.catalog.key or not ident:
                    continue
                if row["outcome"] == "deferred":
                    # Only a plan that still fits the owned songs (``Fills``'s own check),
                    # with the release it saved: nothing asked.
                    if self.planned is not None and planned is None:
                        planned = await self.planned(album_id)
                    if planned is not None and str(planned.ref) == ref:
                        found[ref] = planned
                    continue
                release = await self._fetched(ref, ident, skips, evidence)
                if release is not None:
                    found[ref] = release
        evidence.releases = list(found.values())
        evidence.refs = sorted(refs)
        return evidence

    async def _fetched(
        self, ref: str, ident: str, skips: Skips, evidence: AlbumEvidence
    ) -> CatalogRelease | None:
        """A matched release asked of the configured catalog, once a pass."""
        if ref in skips.releases:
            return skips.releases[ref]
        if self.catalog is None or skips.skips(MAIN):
            evidence.missing = f"{MAIN}: {skips.reasons.get(MAIN, 'skipped')}"
            return None
        try:
            release: CatalogRelease | None = await self.catalog.album(ident)
            skips.answered(MAIN)
        except CatalogError as exc:
            if exc.kind != "not_found":
                skips.failed(MAIN, exc.reason, addon=False)
                evidence.missing = f"{MAIN}: {exc.reason}"
                return None
            release = None
        skips.releases[ref] = release
        return release

    async def album(
        self,
        artist: str,
        title: str,
        releases: Sequence[CatalogRelease],
        skips: Skips | None = None,
        tracks: Sequence[tuple[str, int]] = (),
    ) -> Resolution:
        """The album's list from its own ``releases`` (module docstring): "resolved" with
        the album text's own spelling of each name (source "release", or "<kind>_album"
        when a catalog for artist lists overrode the configured catalog's one artist),
        "ambiguous" ("one_artist", "lists_differ", "release_partial" when a release names
        only one of the text's artists and no catalog for artist lists names them all, or
        "release_differs" when a release credits other artists than the text: never left
        to the songs' lists) or
        "unresolved" (none of them lists its artists). ``tracks``: the album's songs in order
        (title, length in ms), which MusicBrainz's album must have to override a one-artist
        answer. ``Unavailable``
        when a catalog that could settle it could not be asked."""
        skips = skips if skips is not None else Skips()
        counted: dict[tuple[str, ...], str] = {}
        vetoed = differs = partial = False
        for release in releases:
            try:
                names = await self._album_names(release, skips)
            except CatalogError as exc:
                skips.failed(MAIN, exc.reason, addon=False)
                raise Unavailable(
                    "the catalog could not be asked", failed=[f"{MAIN}: {exc.reason}"]
                ) from None
            if names is None:
                continue
            if _one_artist(artist, names):
                vetoed = True
                continue
            if len(names) == 1 and one_of(artist, names[0]):
                # Only one of the text's artists named (a catalog that gives the first
                # artist alone beside its joined credit): as a one-artist answer, settled
                # by a catalog for artist lists that names them all.
                partial = True
                continue
            spelled = listed(artist, names)
            if spelled is not None:
                counted.setdefault(tuple(spelled), "release")
            else:
                differs = True
        if differs:
            return Resolution("ambiguous", source="release_differs")
        if (vetoed or partial) and not counted:
            lists, vetoes, failed = await self._albums_elsewhere(artist, title, tracks, skips)
            if failed:  # (evidence not complete: asked again later)
                raise Unavailable(
                    "a catalog for artist lists could not be asked",
                    failed=[f"{a.name}: {skips.reasons.get(a.name, '')}" for a in self.overriding
                            if a.name in skips.reasons],
                )  # fmt: skip
            if not vetoes and len(lists) == 1:
                names, source = next(iter(lists.items()))
                return Resolution("resolved", names, source)
            if not vetoed:
                return Resolution("ambiguous", source="release_partial", vetoed_by=tuple(vetoes))
            return Resolution("ambiguous", source="one_artist", vetoed_by=(MAIN, *vetoes))
        if vetoed:
            return Resolution("ambiguous", source="one_artist", vetoed_by=(MAIN,))
        if len(counted) > 1:
            return Resolution("ambiguous", source="lists_differ")
        if counted:
            names, source = next(iter(counted.items()))
            return Resolution("resolved", names, source)
        return Resolution("unresolved")

    async def _album_names(self, release: CatalogRelease, skips: Skips) -> tuple[str, ...] | None:
        """The album artists the catalog lists for a release, else its artist items'."""
        if release.artists:
            return _named(release.artists)
        if release.artist_refs:
            return await self._items(release.artist_refs, skips)
        return None

    async def _albums_elsewhere(
        self, artist: str, title: str, tracks: Sequence[tuple[str, int]], skips: Skips
    ) -> tuple[dict[tuple[str, ...], str], list[str], bool]:
        """MusicBrainz's lists (``OVERRIDING``) for its albums of the album's title and text
        (a search) that are this album: the same version of the title (a live album of the
        same name is not) and the same songs in the same order - each of the same title as
        a recording (its version kept: "(Live)" is another) and length. Returns the lists
        that are exactly the text, by source; those that named one artist with the whole
        text; whether it could not be asked."""
        first = (credit_names(artist) or [artist])[0]
        wanted = recording_key(title)
        term = f"{core_title(title)} {first}".strip()
        lists: dict[tuple[str, ...], str] = {}
        vetoes: list[str] = []
        failed = False
        for asked in self.overriding:
            if skips.skips(asked.name):
                failed = True  # (skipped for the pass after failing: asked again later)
                continue
            try:
                results = await search_only(asked.catalog, term, 10, ALBUMS)
            except CatalogError as exc:
                skips.failed(asked.name, exc.reason, addon=False)
                failed = True
                continue
            skips.answered(asked.name)
            for album in results.albums:
                names = _named(album.artists)
                if names is None or recording_key(album.title) != wanted:
                    continue
                try:
                    same = bool(tracks) and await self._same_songs(asked, album, tracks, skips)
                except CatalogError:
                    failed = True  # (its songs not had: no list or veto from this search)
                    break
                if not same:
                    continue
                if _one_artist(artist, names):
                    if asked.name not in vetoes:
                        vetoes.append(asked.name)
                    continue
                spelled = listed(artist, names)
                if spelled is not None:
                    lists.setdefault(tuple(spelled), f"{asked.prefix}album")
        return lists, vetoes, failed

    async def _same_songs(
        self,
        asked: Asked,
        album: CatalogRelease,
        songs: Sequence[tuple[str, int]],
        skips: Skips,
    ) -> bool:
        """Whether another catalog's album has the album's songs: as many, in the same
        order, each the same recording by its title (version kept) and length (its tracks
        asked for when the search gave none)."""
        tracks = album.tracks
        if not tracks:
            try:
                tracks = (await asked.catalog.album(album.ref.id)).tracks
            except CatalogError as exc:
                if exc.kind == "not_found":
                    return False
                skips.failed(asked.name, exc.reason, addon=False)
                raise
        ordered = sorted(tracks, key=lambda t: (t.disc, t.number))
        return len(ordered) == len(songs) and all(
            recording_key(track.title) == recording_key(name)
            and bool(track.duration_ms and length)
            and close_duration(track.duration_ms, length, SAME_LENGTH_MS)
            for track, (name, length) in zip(ordered, songs, strict=True)
        )


def _found(track: CatalogTrack) -> Found:
    return Found(
        track.ref.id,
        track.title,
        track.artist,
        float(track.duration_ms),
        track.isrc,
        None,
        track.album_title,
    )


def song_subject(song: dict[str, Any]) -> Subject:
    """A Navidrome song (native API) as a subject."""
    tags = song.get("tags") if isinstance(song.get("tags"), dict) else {}
    isrcs = tags.get("isrc") if isinstance(tags, dict) else None
    return Subject(
        song_id=str(song.get("id") or ""),
        artist=str(song.get("artist") or ""),
        title=str(song.get("title") or ""),
        duration_ms=int(float(song.get("duration") or 0) * 1000),
        isrcs=tuple(str(i).upper() for i in isrcs if str(i).strip())
        if isinstance(isrcs, list)
        else (),
    )

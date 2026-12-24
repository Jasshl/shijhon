"""Songs and artists listened together, as ListenBrainz knows them from its users' listening
sessions: a source of similar songs beside Last.fm's (``similar.py``) and Navidrome's own,
for radio from catalog items, discovery mixes' candidates and the agents'
``find_listened_together``. Also, for accounts that choose them, a person's public
ListenBrainz listens as their listening history (``listens``, by the username they enter)
and MusicBrainz's community tags of songs (``tags``, the tags of the recordings the lookup
finds).

On unless ``[listenbrainz] enabled`` is off, for everyone, without an account. A similarity
or tag request names an artist and a song, or the MusicBrainz IDs ListenBrainz gave for
them, and nothing else: no account, no listening history. A listens request names only the
username. The answers are names; what they are in the library or the catalog is found
elsewhere.

- Names to a recording. Only a song's canonical MusicBrainz recording has similar
  recordings, so a song is tried in up to three steps, each one request, until a recording
  with similar recordings is found: ListenBrainz Labs' artist credit and recording lookup of
  the exact names (punctuation, accents and capitals aside; several names in one request);
  with a token (``[listenbrainz] token``, an administrator's, for everyone) ListenBrainz's
  own metadata lookup, which matches names more loosely; and Labs' recording search for the
  song's lead artist and title, of whose results only one credited to that lead artist with
  that title (both folded, the title without qualifiers such as "(Radio Edit)") and not
  tried yet is taken - the one whose credit names most of the song's featured artists. The
  exact lookup often finds a compilation's or a single's copy of a song with a featured
  credit, which has no similar recordings: the search finds the original.
- A recording to similar recordings, and an artist to similar artists: Labs' session-based
  lists, the most similar first. An artist's MusicBrainz ID is told by the lookup of a few
  of its songs.

Labs is experimental, so every answer is optional and nothing waits for it long. ListenBrainz
asks an application for at most one request a second: requests are paced so, for everything
together, and each one is bounded by ``timeout_seconds`` with its wait for a turn. A request
that cannot get its turn in time is given up without blaming ListenBrainz; one that gets its
turn is sent only if ListenBrainz is still on and not resting. A failure, an unreadable
answer or a rate limit rests ListenBrainz - a rate limit for as long as it says, within
bounds - and while it rests nothing is asked: callers get :class:`ListeningUnavailable` at
once and go on with Last.fm's answer, or none. Answers, also "nothing known", are kept in
memory for a day (similarity changes slowly); failures are not, and neither is what was
looked up while the token was refused. A changed token forgets what depended on it. The
token is sent only to api.listenbrainz.org and is never logged; logs never carry a name
either.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import time
from collections import Counter, OrderedDict
from collections.abc import Callable, MutableMapping, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar
from urllib.parse import quote

import anyio
import httpx
from aiolimiter import AsyncLimiter
from async_lru import alru_cache

from shijhon.config import ListenBrainzSettings
from shijhon.delivery.netpolicy import USER_AGENT
from shijhon.matching.normalize import core_title, credit_names, featured_names, fold, lead_credit
from shijhon.playlists.model import is_text

log = logging.getLogger(__name__)

API = "https://api.listenbrainz.org"
LABS = "https://labs.api.listenbrainz.org"
MUSICBRAINZ = "https://musicbrainz.org/ws/2"
# Labs' algorithms (the names it accepts): sessions over about twenty years of listens.
SONGS_ALGORITHM = "session_based_days_7500_session_300_contribution_5_threshold_15_limit_50_skip_30"
ARTISTS_ALGORITHM = (
    "session_based_days_7500_session_300_contribution_5_threshold_10_limit_100_filter_True_skip_30"
)
BODY_LIMIT = 2_000_000
CACHE_SECONDS = 24 * 3600.0
CACHE_SIZE = 4096
REST_SECONDS = 60.0  # nothing is asked for this long after a failure
LONGEST_REST = 600.0  # ... nor longer than this after a rate limit, whatever it says
LOOKUP_ROWS = 50  # names in one Labs lookup at most
SEARCH_ROWS = 10  # results of a recording search that are looked at
NAME_LENGTH = 300
TITLES = 5  # an artist's song titles looked up to tell its MusicBrainz ID
# A user's listens in one request: an answer within BODY_LIMIT even with long listens
# (about 5 kB each); a page still too large is asked for again at half its size.
LISTENS_PAGE = 400
FEWEST_LISTENS = 25
MBID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# Words of a title that mark another version of a song, and of a credit that mark another
# artist's rendition of it: a search result with one the song's own names lack is not it.
VERSION_WORDS = re.compile(
    r"\b(live|karaoke|instrumental|covers?|tribute|remix(?:es|ed)?|rmx|acoustic|demo|"
    r"unplugged|a ?cappella|acapella|orchestral|symphonic|rehearsal|reprise|lullaby|"
    r"8[- ]bit|re-?recorded|sped up|slowed)\b",
    re.IGNORECASE,
)
RENDITION_WORDS = re.compile(
    r"\b(karaoke|tribute|covers?|made famous|in the style of|originally performed)\b",
    re.IGNORECASE,
)

type Names = tuple[tuple[str, str], ...]  # (artist, title) of a song, or of its variants
type Similar = tuple[tuple[str, str, float], ...]  # (artist, title, score: the first's 1.0)
type Tagged = list[tuple[str, int]]  # MusicBrainz tags and genres: (name, votes)


class ListeningUnavailable(Exception):
    """ListenBrainz is off, resting, busy or did not answer usably: nothing is known now."""


class _Refused(Exception):
    """The token was refused for metadata or an artist's top recordings."""


class _Missing(Exception):
    """ListenBrainz knows no user of that name (its listens only)."""


class _TooLarge(ListeningUnavailable):
    """An answer larger than ``BODY_LIMIT``."""


class ListensRefused(Exception):
    """ListenBrainz knows no user of the name whose listens were asked for."""


@dataclass(frozen=True)
class Recording:
    mbid: str
    artists: tuple[str, ...]  # its artists' MusicBrainz IDs
    credit: str  # its artist credit, as MusicBrainz writes it


class _Kept[K, V]:
    """Answers kept for a day, the newest ``CACHE_SIZE``."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self.clock = clock
        self.items: OrderedDict[K, tuple[float, V]] = OrderedDict()

    def get(self, key: K) -> tuple[V] | None:
        """(The answer,), or None when none is kept."""
        found = self.items.get(key)
        if found is None or self.clock() - found[0] > CACHE_SECONDS:
            self.items.pop(key, None)
            return None
        self.items.move_to_end(key)
        return (found[1],)

    def put(self, key: K, value: V) -> None:
        self.items[key] = (self.clock(), value)
        self.items.move_to_end(key)
        while len(self.items) > CACHE_SIZE:
            self.items.popitem(last=False)

    def clear(self) -> None:
        self.items.clear()


def clean(value: Any) -> str:
    """A name fit to send or show, or "" (controls and line breaks never are)."""
    name = " ".join(str(value or "").split())[:NAME_LENGTH]
    return name if is_text(name) else ""


def lead(credit: str) -> str:
    """A credit's lead artist: without the artists it features."""
    return (featured_names(credit) or [credit])[0].strip()


def _marks(pattern: re.Pattern[str], text: str) -> set[str]:
    return {" ".join(m.lower().replace("-", " ").split()) for m in pattern.findall(text)}


def same_version(wanted_credit: str, wanted_title: str, credit: str, title: str) -> bool:
    """Whether a search result is the song itself as far as its names tell: no version
    word in its title (live, karaoke, remix...) and no rendition word in its credit
    (karaoke, tribute, covers...) that the song's own names lack."""
    return _marks(VERSION_WORDS, title) <= _marks(VERSION_WORDS, wanted_title) and _marks(
        RENDITION_WORDS, credit
    ) <= _marks(RENDITION_WORDS, wanted_credit)


def _mbid(value: Any) -> str:
    return value if isinstance(value, str) and MBID.fullmatch(value) else ""


def _recording(row: Any) -> Recording | None:
    if not isinstance(row, dict) or not (mbid := _mbid(row.get("recording_mbid"))):
        return None
    listed = row.get("artist_mbids")
    artists = tuple(a for a in listed if _mbid(a)) if isinstance(listed, list) else ()
    return Recording(mbid, artists, clean(row.get("artist_credit_name")))


def _tagged(rows: Any) -> Tagged:
    """MusicBrainz tags as ListenBrainz's metadata lists them: (name, votes), most first."""
    found: dict[str, int] = {}
    for row in rows if isinstance(rows, list) else ():
        name = row.get("tag") if isinstance(row, dict) else None
        votes = row.get("count") if isinstance(row, dict) else None
        if (
            isinstance(name, str)
            and isinstance(votes, int)
            and not isinstance(votes, bool)
            and votes > 0
            and (name := clean(name))
        ):
            found[name] = max(votes, found.get(name, 0))
    return sorted(found.items(), key=lambda pair: -pair[1])


def _score(row: dict[str, Any]) -> float:
    try:
        score = float(row.get("score") or 0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return score if math.isfinite(score) and score > 0 else 0.0


def _song_key(artist: str, title: str) -> tuple[str, str]:
    return fold(artist), fold(title)


def _top_songs(rows: list[tuple[str, str, int]]) -> list[tuple[str, str, int]]:
    best: dict[str, tuple[str, str, int]] = {}
    for artist, title, count in sorted(rows, key=lambda r: (-r[2], r[1])):
        if artist and title and count >= 0:
            best.setdefault(core_title(title), (artist, title, count))
    return list(best.values())[:25]


class ListenBrainz:
    # The HTTP transport; None: the network. (The tests set a stand-in.)
    transport: ClassVar[httpx.AsyncBaseTransport | None] = None

    def __init__(
        self,
        settings: ListenBrainzSettings,
        *,
        clock: Callable[[], float] = time.monotonic,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings  # read at every request: the dashboard changes it at once
        self.clock = clock
        self.http = httpx.AsyncClient(
            transport=transport or self.transport,
            trust_env=False,
            timeout=30.0,  # (each request is bounded by timeout_seconds as a whole)
            headers={"user-agent": USER_AGENT},
        )
        self.pace = AsyncLimiter(1, 1)  # one request a second, as ListenBrainz asks
        self.resting_until = 0.0
        self.listens_page = LISTENS_PAGE  # (smaller after a page too large)
        self.requests = 0  # observable in tests
        self._refused = ""  # the fingerprint of the token last refused (said once)
        self._token = self._fingerprint()  # ... of the token the answers below were found with
        cached = alru_cache(maxsize=CACHE_SIZE, ttl=CACHE_SECONDS)
        self._exact: _Kept[tuple[str, str], Recording | None] = _Kept(clock)
        self._metadata = cached(self._ask_metadata)  # (keyed by the token's fingerprint)
        self._search = cached(self._ask_search)
        self._similar_songs = cached(self._ask_similar_songs)
        self._artist_ids = cached(self._ask_artist_id)
        self._similar_artists = cached(self._ask_similar_artists)
        self._songs: _Kept[Names, Similar] = _Kept(clock)  # a song's answer, by its names
        self._artists: _Kept[str, tuple[str, ...]] = _Kept(clock)  # an artist's, by name

    @property
    def on(self) -> bool:
        return self.settings.enabled

    @property
    def available(self) -> bool:
        """On and not resting: a request now would be sent."""
        return self.on and self.clock() >= self.resting_until

    async def aclose(self) -> None:
        await self.http.aclose()

    # --- what callers ask -------------------------------------------------------------------

    def known_songs(self, names: Sequence[tuple[str, str]]) -> Similar | None:
        """The answer of ``similar_songs`` for these names when one is kept: nothing asked."""
        self._token_check()
        found = self._songs.get(tuple(names))
        return found[0] if found is not None else None

    def known_artists(self, name: str) -> tuple[str, ...] | None:
        """The answer of ``similar_artists`` for this name when one is kept."""
        found = self._artists.get(fold(name))
        return found[0] if found is not None else None

    async def similar_songs(self, names: Sequence[tuple[str, str]], limit: int) -> Similar:
        """The songs most often listened together with this one, the most similar first;
        none for a song ListenBrainz does not know. ``names``: the song's (artist, title)
        as the catalog writes it, then variants of it."""
        return (await self.similar_songs_kept(names, limit))[0]

    async def similar_songs_kept(
        self, names: Sequence[tuple[str, str]], limit: int
    ) -> tuple[Similar, bool]:
        """(``similar_songs``, whether the answer may be kept): not when it was found while
        the token was refused or changed - a valid token may find more."""
        self._token_check()
        wanted = tuple(names)[:LOOKUP_ROWS]
        if (kept := self._songs.get(wanted)) is not None:
            return kept[0][:limit], True
        token = self._token
        found, keep = await self._songs_of(wanted)
        keep = keep and token == self._token
        if keep:
            self._songs.put(wanted, found)
        return found[:limit], keep

    async def lookup_songs(self, songs: Sequence[tuple[str, str]]) -> None:
        """Prime exact recording IDs so related lookups share a batch request."""
        for start in range(0, len(songs), LOOKUP_ROWS):
            await self._lookup(tuple(songs[start : start + LOOKUP_ROWS]))

    async def similar_to_many(
        self, songs: Sequence[tuple[str, str]], found: MutableMapping[int, Similar]
    ) -> None:
        """The similar songs of each of several songs, by their position, into ``found``
        as they come (what came stays when the caller stops waiting). Their exact lookups
        go in one request. Songs ListenBrainz does not know have none; a failure ends the
        rest."""
        self._token_check()
        await self.lookup_songs(songs)
        for at, song in enumerate(songs):
            if similar := await self.similar_songs([song], LOOKUP_ROWS * 2):
                found[at] = similar

    async def similar_artists(self, name: str, titles: Sequence[str], limit: int) -> list[str]:
        """The names of the artists most often listened together with this one, the most
        similar first; none for an artist ListenBrainz does not know. ``titles``: some of
        its songs, which tell who it is."""
        if (kept := self._artists.get(fold(name))) is not None:
            return list(kept[0])[:limit]
        wanted = tuple(dict.fromkeys(t for t in (clean(t) for t in titles) if t))[:TITLES]
        if not clean(name) or not wanted:
            return []
        artist = await self._artist_ids(clean(name), wanted)
        found = await self._similar_artists(artist) if artist else ()
        self._artists.put(fold(name), found)
        return list(found)[:limit]

    async def listens(self, user: str, before: int) -> tuple[list[tuple[int, str, str, str]], bool]:
        """A page of a ListenBrainz user's public listens before ``before`` (Unix time),
        the newest first: (listened at, artist, title, album), and whether more may follow
        (the page is full). :class:`ListensRefused` for a user ListenBrainz does not know.
        A failure here is this history's alone: it never rests ListenBrainz for radio,
        discovery mixes, agents or tags (a rate limit still does)."""
        count = self.listens_page
        while True:
            try:
                data = await self._request(
                    "GET",
                    f"{API}/1/user/{quote(user, safe='')}/listens",
                    params={"max_ts": str(before), "count": str(count)},
                    missing_user=True,
                    rests=False,
                )
                break
            except _Missing:
                raise ListensRefused from None
            except _TooLarge:
                if count <= FEWEST_LISTENS:
                    raise
                count = self.listens_page = max(FEWEST_LISTENS, count // 2)
        payload = data.get("payload") if isinstance(data, dict) else None
        rows = payload.get("listens") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            raise ListeningUnavailable
        found: list[tuple[int, str, str, str]] = []
        for row in rows:
            meta = row.get("track_metadata") if isinstance(row, dict) else None
            at = row.get("listened_at") if isinstance(row, dict) else None
            if not isinstance(meta, dict) or not isinstance(at, int) or isinstance(at, bool):
                continue
            artist, title = clean(meta.get("artist_name")), clean(meta.get("track_name"))
            if artist and title:
                found.append((at, artist, title, clean(meta.get("release_name"))))
        return found, len(rows) >= count

    async def tags(self, songs: Sequence[tuple[str, str]]) -> dict[int, tuple[Tagged, Tagged]]:
        """MusicBrainz's community tags and genres of each song, by its position: (its
        recording's, its artists'), each as (name, votes). A song whose recording the exact
        lookup does not find has none. Two requests for up to ``LOOKUP_ROWS`` songs: Labs'
        lookup, then ListenBrainz's metadata of the recordings found."""
        found: dict[int, tuple[Tagged, Tagged]] = {}
        for start in range(0, len(songs), LOOKUP_ROWS):
            part = tuple(songs[start : start + LOOKUP_ROWS])
            recordings = await self._lookup(part)
            ids = sorted({r.mbid for r in recordings if r is not None})
            data: Any = {}
            if ids:
                data = await self._request(
                    "POST",
                    f"{API}/1/metadata/recording/",
                    body={"recording_mbids": ids, "inc": "tag"},
                )
            if not isinstance(data, dict):
                raise self._failed("an unreadable answer")
            for at, recording in enumerate(recordings):
                entry = data.get(recording.mbid) if recording is not None else None
                block = entry.get("tag") if isinstance(entry, dict) else None
                block = block if isinstance(block, dict) else {}
                found[start + at] = (_tagged(block.get("recording")), _tagged(block.get("artist")))
        return found

    # --- a song's recording -----------------------------------------------------------------

    async def _songs_of(self, names: Names) -> tuple[Similar, bool]:
        """(The similar songs of the first recording of the song that has some, whether
        the answer may be kept): the exact lookup, the loose one (with a token), the
        search - each step only when the ones before found no recording with any."""
        tried: set[str] = set()
        keep = True
        for step in ("exact", "loose", "search"):
            try:
                if step == "exact":
                    found = await self._first_exact(names)
                elif step == "loose":
                    found = await self._metadata_lookup(names)
                else:
                    found = await self._searched(names, tried)
            except _Refused:
                keep = False  # (found again with a valid token)
                continue
            if found is None or found.mbid in tried:
                continue
            tried.add(found.mbid)
            if similar := await self._similar_songs(found.mbid):
                return similar, keep
        return (), keep

    async def _first_exact(self, names: Names) -> Recording | None:
        found = await self._lookup(names)
        return next((r for r in found if r is not None), None)

    async def _lookup(self, names: Names) -> list[Recording | None]:
        """Labs' artist credit and recording lookup of each (artist, title); the names not
        kept from before in one request."""
        rows = [(at, clean(a), clean(t)) for at, (a, t) in enumerate(names)]
        found: list[Recording | None] = [None] * len(names)
        asked: list[tuple[int, str, str]] = []
        for at, artist, title in rows:
            if not artist or not title:
                continue
            if (kept := self._exact.get(_song_key(artist, title))) is not None:
                found[at] = kept[0]
            elif (artist, title) not in {(a, t) for _, a, t in asked}:
                asked.append((at, artist, title))
        if not asked:
            return found
        data = await self._request(
            "POST",
            f"{LABS}/acr-lookup/json",
            body=[{"artist_credit_name": a, "recording_name": t} for _, a, t in asked],
        )
        if not isinstance(data, list):
            raise self._failed("an unreadable answer")
        answered: dict[int, Recording | None] = {}
        for row in data:
            index = row.get("index") if isinstance(row, dict) else None
            if isinstance(index, int) and 0 <= index < len(asked):
                answered[index] = _recording(row)
        for index, (_, artist, title) in enumerate(asked):
            self._exact.put(_song_key(artist, title), answered.get(index))
        for at, artist, title in rows:
            if found[at] is None and artist and title:
                kept = self._exact.get(_song_key(artist, title))
                found[at] = kept[0] if kept is not None else None
        return found

    async def _metadata_lookup(self, names: Names) -> Recording | None:
        """ListenBrainz's metadata lookup of the song as the catalog names it (it needs the
        token); None without one. :class:`_Refused` when the token is refused."""
        if not self.settings.api_token() or not names:
            return None
        if self._fingerprint() == self._refused:
            raise _Refused  # (not asked again with it; nothing found is kept)
        artist, title = clean(names[0][0]), clean(names[0][1])
        if not artist or not title:
            return None
        return await self._metadata(self._fingerprint(), artist, title)

    async def _ask_metadata(self, fingerprint: str, artist: str, title: str) -> Recording | None:
        """(Kept by the token's fingerprint with the names: a refusal raises, so it is not
        kept, and another token asks again.)"""
        try:
            data = await self._request(
                "GET",
                f"{API}/1/metadata/lookup/",
                params={"artist_name": artist, "recording_name": title},
                token=self.settings.api_token(),
            )
        except _Refused:
            self._token_refused(fingerprint)
            raise
        if not isinstance(data, dict):
            raise self._failed("an unreadable answer")
        return _recording(data)

    async def _searched(self, names: Names, tried: set[str]) -> Recording | None:
        """Labs' recording search for the song's lead artist and title: of its results
        credited to that lead artist with that title and not tried yet, the one whose credit
        names most of the song's featured artists, the first among equals. A result marked as
        another version (live, karaoke, a remix...) or another artist's rendition (karaoke,
        tribute, covers...) that the song's own names do not mark is never taken."""
        if not names:
            return None
        credit, full = clean(names[0][0]), clean(names[0][1])
        artist, title = lead(credit), core_title(full) or ""
        if not fold(artist) or not fold(title):
            return None
        featured = [fold(name) for name in featured_names(credit)[1:] if fold(name)]
        best: tuple[int, Recording] | None = None
        for row in await self._search(f"{artist} {title}"):
            mbid = _mbid(row.get("recording_mbid"))
            found, named_title = (
                clean(row.get("artist_credit_name")),
                clean(row.get("recording_name")),
            )
            if (
                mbid
                and mbid not in tried
                and fold(lead(found)) == fold(artist)
                and fold(core_title(named_title)) == fold(title)
                and same_version(credit, full, found, named_title)
            ):
                named = sum(1 for name in featured if name in fold(found))
                if best is None or named > best[0]:
                    best = (named, Recording(mbid, (), found))
        return best[1] if best is not None else None

    async def _ask_search(self, query: str) -> tuple[dict[str, Any], ...]:
        data = await self._request("GET", f"{LABS}/recording-search/json", params={"query": query})
        if not isinstance(data, list):
            raise self._failed("an unreadable answer")
        return tuple(row for row in data[:SEARCH_ROWS] if isinstance(row, dict))

    # --- similar recordings and artists -----------------------------------------------------

    async def _ask_similar_songs(self, mbid: str) -> Similar:
        data = await self._request(
            "GET",
            f"{LABS}/similar-recordings/json",
            params={"recording_mbids": mbid, "algorithm": SONGS_ALGORITHM},
        )
        if not isinstance(data, list):
            raise self._failed("an unreadable answer")
        rows = [r for r in data if isinstance(r, dict) and r.get("recording_mbid") != mbid]
        top = max((_score(r) for r in rows), default=0.0) or 1.0
        found: dict[tuple[str, str], float] = {}
        for row in sorted(rows, key=lambda r: -_score(r)):
            pair = (clean(row.get("artist_credit_name")), clean(row.get("recording_name")))
            if all(pair):
                found.setdefault(pair, round(_score(row) / top, 4))
        return tuple((artist, title, score) for (artist, title), score in found.items())

    async def _ask_artist_id(self, name: str, titles: tuple[str, ...]) -> str | None:
        """The MusicBrainz ID of the one artist the lookup of these songs credits under
        this name, most often."""
        votes = Counter(
            found.artists[0]
            for found in await self._lookup(tuple((name, title) for title in titles))
            if found is not None and len(found.artists) == 1 and fold(found.credit) == fold(name)
        )
        return votes.most_common(1)[0][0] if votes else None

    async def _ask_similar_artists(self, mbid: str) -> tuple[str, ...]:
        return tuple(name for _, name, _ in await self.neighbors(mbid))

    async def neighbors(self, mbid: str) -> list[tuple[str, str, float]]:
        """Similar artists with their IDs and scores relative to the strongest match."""
        data = await self._request(
            "GET",
            f"{LABS}/similar-artists/json",
            params={"artist_mbids": mbid, "algorithm": ARTISTS_ALGORITHM},
        )
        if not isinstance(data, list):
            raise self._failed("an unreadable answer")
        rows = [r for r in data if isinstance(r, dict) and r.get("artist_mbid") != mbid]
        top = max((_score(r) for r in rows), default=0.0) or 1.0
        found: dict[str, tuple[str, str, float]] = {}
        for row in sorted(rows, key=lambda r: -_score(r)):
            if name := clean(row.get("name")):
                found.setdefault(
                    fold(name), (_mbid(row.get("artist_mbid")), name, _score(row) / top)
                )
        return list(found.values())

    async def artist_id(self, name: str, titles: Sequence[str]) -> str:
        """Prefer the credit of a known song. A cold start can give just a name."""
        if titles and (found := await self._artist_ids(name, tuple(titles[:TITLES]))):
            return found
        if titles:  # no recording confirmed this name
            return ""
        phrase = name.replace("\\", "\\\\").replace('"', '\\"')
        data = await self._request(
            "GET",
            f"{MUSICBRAINZ}/artist",
            params={"query": f'artist:"{phrase}"', "limit": "10", "fmt": "json"},
            rests=False,
        )
        artists = data.get("artists") if isinstance(data, dict) else None
        if not isinstance(artists, list):
            raise ListeningUnavailable
        return next(
            (
                _mbid(artist.get("id"))
                for artist in artists
                if isinstance(artist, dict) and fold(clean(artist.get("name"))) == fold(name)
            ),
            "",
        )

    async def recording_leads(self, names: Names) -> list[tuple[str, str] | None]:
        """Return the first credited artist and ID from an exact recording lookup."""
        leads: list[tuple[str, str] | None] = []
        for row in await self._lookup(names):
            if not row or not row.artists or not row.credit:
                leads.append(None)
                continue
            names_in_credit = credit_names(row.credit)
            # A single artist's name can contain a separator.
            if len(row.artists) == 1:
                name = row.credit
            elif len(names_in_credit) == len(row.artists):
                name = names_in_credit[0]
            else:
                leads.append(None)
                continue
            leads.append((lead_credit(name), row.artists[0]))
        return leads

    async def artist_listeners(self, ids: list[str]) -> dict[str, int | None]:
        """Distinct listeners of each artist. A missing count says nothing about reach."""
        data = await self._request(
            "POST", f"{API}/1/popularity/artist", body={"artist_mbids": ids}, rests=False
        )
        if not isinstance(data, list):
            raise ListeningUnavailable
        result: dict[str, int | None] = {}
        for row in data:
            if not isinstance(row, dict) or (artist := _mbid(row.get("artist_mbid"))) not in ids:
                continue
            count = row.get("total_user_count")
            if count is None or (type(count) is int and count >= 0):
                result[artist] = count
        return result

    async def popularity(self, names: Sequence[tuple[str, str]]) -> list[int]:
        """Total listens for a batch of songs. Unknown recordings have no listens."""
        result: list[int] = []
        for start in range(0, len(names), LOOKUP_ROWS):
            rows = await self._lookup(tuple(names[start : start + LOOKUP_ROWS]))
            ids = sorted({r.mbid for r in rows if r is not None})
            counts = await self._counts(ids) if ids else {}
            result.extend(counts.get(row.mbid, 0) if row else 0 for row in rows)
        return result

    async def _counts(self, ids: list[str]) -> dict[str, int]:
        data = await self._request(
            "POST", f"{API}/1/popularity/recording", body={"recording_mbids": ids}, rests=False
        )
        if not isinstance(data, list):
            raise ListeningUnavailable
        return {
            _mbid(row.get("recording_mbid")): count
            for row in data
            if isinstance(row, dict)
            and isinstance(count := row.get("total_listen_count"), int)
            and count >= 0
        }

    async def top_songs(self, mbid: str) -> list[tuple[str, str, int]]:
        """An artist's most played recordings, one per title. Without an accepted
        token, combine official MusicBrainz recordings with public listen counts.
        Only the ListenBrainz API ever receives a token.
        """
        if not _mbid(mbid):
            return []
        self._token_check()
        token = self.settings.api_token()
        fingerprint = self._token
        if token and self._refused != fingerprint:
            try:
                data = await self._request(
                    "GET",
                    f"{API}/1/popularity/top-recordings-for-artist/{mbid}",
                    token=token,
                    rests=False,
                )
            except _Refused:
                self._token_refused(fingerprint)
            except _TooLarge:
                pass
            else:
                if isinstance(data, list):
                    return _top_songs(
                        [
                            (
                                clean(r.get("artist_name")),
                                clean(r.get("recording_name")),
                                count
                                if isinstance(count := r.get("total_listen_count"), int)
                                else 0,
                            )
                            for r in data
                            if isinstance(r, dict)
                        ]
                    )
        query = (
            f"arid:{mbid} AND status:official AND primarytype:(album OR single OR ep)"
            " AND NOT secondarytype:(live OR compilation OR remix OR demo OR dj-mix"
            " OR mixtape/street) AND video:false"
        )
        songs: list[tuple[str, str, int]] = []
        for offset in range(0, 400, 100):
            page = await self._request(
                "GET",
                f"{MUSICBRAINZ}/recording",
                params={"query": query, "limit": "100", "offset": str(offset), "fmt": "json"},
                rests=False,
            )
            rows = page.get("recordings") if isinstance(page, dict) else None
            if not isinstance(rows, list):
                raise ListeningUnavailable
            names: dict[str, tuple[str, str]] = {}
            for row in rows:
                if not isinstance(row, dict) or not (ident := _mbid(row.get("id"))):
                    continue
                credits = row.get("artist-credit")
                if isinstance(credits, list):
                    artist = clean(
                        "".join(
                            str(c.get("name") or "") + str(c.get("joinphrase") or "")
                            for c in credits
                            if isinstance(c, dict)
                        )
                    )
                    names[ident] = (artist, clean(row.get("title")))
            if names:
                counts = await self._counts(list(names))
                songs.extend((*name, counts.get(key, 0)) for key, name in names.items())
            if len(rows) < 100 or page.get("count") == offset + len(rows):
                break
        return _top_songs(songs)

    # --- the token --------------------------------------------------------------------------

    def _token_refused(self, fingerprint: str) -> None:
        if self._refused != fingerprint:
            self._refused = fingerprint
            log.warning(
                "listenbrainz: the token was refused; enter a valid one on the"
                " ListenBrainz page (songs are looked up without it meanwhile)"
            )

    def token_fingerprint(self) -> str:
        """Tells tokens apart ("" without one) without being the token: what was saved
        with one token is not used with another."""
        return self._fingerprint()

    def _fingerprint(self) -> str:
        """Of the token in use ("" without one): never the token itself."""
        token = self.settings.api_token()
        return hashlib.sha256(token.encode()).hexdigest()[:16] if token else ""

    def _token_check(self) -> None:
        """A changed token: what was found with the old one (or without one) is forgotten."""
        fingerprint = self._fingerprint()
        if fingerprint != self._token:
            self._token = fingerprint
            self._metadata.cache_clear()
            self._songs.clear()

    # --- the requests -----------------------------------------------------------------------

    async def _request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        body: Any = None,
        token: str = "",
        missing_user: bool = False,
        rests: bool = True,
    ) -> Any:
        """The answer's JSON. ``rests``: whether a failure rests ListenBrainz for every
        request (False for one person's history)."""

        def failed(why: str, kind: type[ListeningUnavailable] = ListeningUnavailable) -> Exception:
            if rests:
                self._rest(REST_SECONDS, why)
            return kind()

        if not self.available:
            raise ListeningUnavailable
        deadline = anyio.current_time() + self.settings.timeout_seconds
        try:
            with anyio.fail_after(self.settings.timeout_seconds):
                await self.pace.acquire()
        except TimeoutError:  # busy with others' requests: no failure of ListenBrainz
            raise ListeningUnavailable from None
        # Turned off, or resting after another request's failure, while this one waited.
        if not self.available:
            raise ListeningUnavailable
        self.requests += 1
        headers = {"authorization": f"Token {token}"} if token else {}
        try:
            with anyio.fail_after(max(0.0, deadline - anyio.current_time())):
                async with self.http.stream(
                    method, url, params=params, json=body, headers=headers
                ) as response:
                    self._limits(response)
                    if token and response.status_code in (401, 403):
                        raise _Refused
                    if missing_user and response.status_code == 404:
                        raise _Missing
                    if response.status_code != 200:
                        raise failed(f"HTTP {response.status_code}")
                    content = bytearray()
                    async for part in response.aiter_bytes():
                        content.extend(part)
                        if len(content) > BODY_LIMIT:
                            raise failed("an answer too large", _TooLarge)
            return json.loads(content)
        except (_Refused, _Missing, ListeningUnavailable):
            raise
        except TimeoutError:
            raise failed("no answer in time") from None
        except httpx.HTTPError as exc:
            raise failed(type(exc).__name__) from None
        except ValueError:
            raise failed("an unreadable answer") from None

    def _limits(self, response: httpx.Response) -> None:
        """A rate limit rests ListenBrainz for as long as it says (``X-RateLimit-Reset-In``),
        also when this answer was the last one allowed."""
        limited = response.status_code == 429
        if not limited and response.headers.get("x-ratelimit-remaining", "").strip() != "0":
            return
        try:
            seconds = float(response.headers.get("x-ratelimit-reset-in", REST_SECONDS))
        except ValueError:
            seconds = REST_SECONDS
        seconds = min(LONGEST_REST, max(1.0, seconds)) if seconds == seconds else REST_SECONDS
        self._rest(seconds, "a rate limit")
        if limited:
            raise ListeningUnavailable

    def _failed(self, why: str) -> ListeningUnavailable:
        self._rest(REST_SECONDS, why)
        return ListeningUnavailable()

    def _rest(self, seconds: float, why: str) -> None:
        until = self.clock() + seconds
        if until > self.resting_until:
            if self.clock() >= self.resting_until:  # (said when a rest begins)
                log.info("listenbrainz: %s; not asked for %gs", why, seconds)
            self.resting_until = until

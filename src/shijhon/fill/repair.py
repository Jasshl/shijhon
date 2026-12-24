"""Identify missing originals of an already matched edition without rematching the album."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from shijhon.catalog.model import (
    CatalogRef,
    CatalogRelease,
    CatalogTrack,
    release_data,
    release_from_data,
)
from shijhon.matching.normalize import close_duration, fold
from shijhon.navidrome.client import NavidromeService
from shijhon.store import Store


@dataclass(frozen=True)
class Gaps:
    release: CatalogRelease
    present: set[str]
    missing: dict[CatalogRef, str]
    owned: int
    blocked: str

    @property
    def titles(self) -> list[str]:
        return [t.title for t in self.release.tracks if t.ref in self.missing]

    @property
    def state(self) -> str:
        # A form for a particular set of missing songs cannot accept a different set.
        data = [
            release_data(self.release),
            sorted(self.present),
            sorted((str(k), v) for k, v in self.missing.items()),
        ]
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:20]

    def confirms(self, fresh: CatalogRelease, *, automatic: bool) -> bool:
        """A current exact catalog link, the same recording and an unambiguous position."""
        old = self.release
        if (
            self.blocked
            or not self.missing
            or fresh.ref != old.ref
            or not _complete(fresh)
            or not _complete(old)
            or fold(old.title) != fold(fresh.title)
            or fold(old.artist) != fold(fresh.artist)
            or (old.clean, old.explicit) != (fresh.clean, fresh.explicit)
        ):
            return False
        tracks = {t.ref: t for t in fresh.tracks}
        if automatic and set(tracks) != {t.ref for t in old.tracks}:
            return False
        return all(
            t.ref in tracks and _same(t, tracks[t.ref])
            for t in old.tracks
            if automatic or t.ref in self.missing
        )


def _complete(release: CatalogRelease) -> bool:
    tracks = release.tracks
    return (
        not release.incomplete
        and release.numbered
        and bool(tracks)
        and (release.track_count is None or release.track_count == len(tracks))
        and all(t.disc > 0 and t.number > 0 and t.album in (None, release.ref) for t in tracks)
        and len({t.ref for t in tracks}) == len(tracks)
        and len({(t.disc, t.number) for t in tracks}) == len(tracks)
    )


def _same(old: CatalogTrack, fresh: CatalogTrack) -> bool:
    return (
        old.ref == fresh.ref
        and (old.disc, old.number, old.explicit, old.clean)
        == (fresh.disc, fresh.number, fresh.explicit, fresh.clean)
        and bool(fold(old.title))
        and fold(old.title) == fold(fresh.title)
        and bool(fold(old.artist))
        and fold(old.artist) == fold(fresh.artist)
        and close_duration(old.duration_ms, fresh.duration_ms)
        and (not old.isrc or fold(old.isrc) == fold(fresh.isrc))
    )


async def inspect_album(
    store: Store, navidrome: NavidromeService, album: str, ref: str
) -> Gaps | None:
    """Read the actual album and its saved links. An absent index row alone proves nothing."""
    saved = await store.fetchone(
        "SELECT data FROM releases WHERE ref=? AND album_id=? AND owned_album_id=?"
        " AND removing_at IS NULL",
        [ref, album, album],
    )
    if not saved:
        return None
    try:
        release = release_from_data(json.loads(saved["data"]))
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    if str(release.ref) != ref:
        return None
    links = await store.fetchall(
        "SELECT l.track_ref,l.song_id,l.owned,p.song_id AS added FROM track_links l"
        " LEFT JOIN placeholders p ON p.song_id=l.song_id AND p.track_ref=l.track_ref"
        " AND p.release_ref=l.release_ref WHERE l.release_ref=?",
        [ref],
    )
    songs = await navidrome.songs_of_album(album)
    present = {str(s["id"]) for s in songs if not s.get("missing")}
    owned = {r["song_id"] for r in links if r["owned"]}
    added = {r["added"] for r in links if not r["owned"]}
    tracks = {str(t.ref): t.ref for t in release.tracks}
    if any(r["track_ref"] not in tracks for r in links):
        return None
    missing = {
        tracks[r["track_ref"]]: str(r["song_id"])
        for r in links
        if r["owned"] and r["song_id"] not in present
    }
    occupied = {
        (int(s.get("discNumber") or 1), int(s.get("trackNumber") or 0))
        for s in songs
        if not s.get("missing")
    }
    blocked = ""
    if not missing:
        blocked = "The original songs are back. Check again to clear this notice."
    elif not added or None in added or not added <= present or present != added | (owned & present):
        blocked = "The songs on this album changed. Check the files before trying again."
    elif (
        len(owned) + len(added) != len(links) or len(tracks) != len(links) or not _complete(release)
    ):
        blocked = "Shijhon can't confirm the original track list for this edition."
    elif any((t.disc, t.number) in occupied for t in release.tracks if t.ref in missing):
        blocked = "Another song occupies a missing track's position."
    return Gaps(release, present, missing, len(owned & present), blocked)

"""What fakes of the artist lists' sources share: an album's own releases, of which these
tests' albums have none (the album pass then takes its songs' lists)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from shijhon.artist_lists.sources import AlbumEvidence, Resolution


class NoReleases:
    async def album_refs(self) -> dict[str, list[str]]:
        return {}

    async def album_releases(self, album_id: str, skips: Any = None) -> AlbumEvidence:
        return AlbumEvidence()

    async def album(
        self, artist: str, title: str, releases: Sequence[Any], skips: Any = None, titles: Any = ()
    ) -> Resolution:
        return Resolution("unresolved")

"""Finding a setting: every setting the dashboard can change, where it is, and a search.

The places come from the same words and groups as the pages (``fields.py``), so a setting
moved, merged or added shows up here as it does there. The dashboard answers a search
without JavaScript (a page of results); with it, the sidebar's field searches the same
places in the browser, from one small list asked for once (``index``).
"""

from __future__ import annotations

import functools
import unicodedata
from dataclasses import dataclass

from shijhon.dashboard import sections
from shijhon.dashboard.fields import Group, grouped

SEP = " \u203a "  # between the parts of where a setting is (a single right angle quote)
LEVELS = ("", "Advanced settings", f"Advanced settings{SEP}Rarely changed")


@dataclass(frozen=True)
class Shown:
    """Where a page shows settings of one section."""

    page: str  # its address under the dashboard
    title: str
    section: str
    only: tuple[str, ...] = ()  # just these settings (empty: all of the section's)
    without: tuple[str, ...] = ()
    # The page shows them its own way: all at this level, under this group title.
    level: int | None = None
    group: str = ""
    anchor: str = ""  # linked to instead of each setting's control (the Add-ons plan)


@dataclass(frozen=True)
class Place:
    key: str  # section.key, as in the configuration file
    id: str  # the control's id on its page
    label: str
    help: str
    page: str
    page_title: str
    group: str
    level: int  # 0: shown first; 1: under "Advanced settings"; 2: under "Rarely changed"
    anchor: str = ""

    @property
    def where(self) -> str:
        """The page, and the folds and group it is in: "Playback, Advanced settings,
        Add-ons that fail", joined by ``SEP``."""
        parts = (self.page_title, LEVELS[self.level], self.group)
        return SEP.join(part for part in parts if part)

    def url(self, prefix: str) -> str:
        """Its address: the page opened at the setting, with the folds it is in open (the
        page reads ``show``; without JavaScript too)."""
        if self.anchor:
            return f"{prefix}/{self.page}#{self.anchor}"
        show = f"?show={self.id}" if self.level else ""
        return f"{prefix}/{self.page}{show}#{self.id}"


def _level(group: Group) -> int:
    return 2 if group.rare else 1 if group.more else 0


@functools.lru_cache(maxsize=8)
def places(pages: tuple[Shown, ...], kind: str) -> tuple[Place, ...]:
    """Every setting the pages show, in the sidebar's order; the Catalog page's with the
    catalog ``kind``'s own settings. The second of two settings shown in one row (a range's
    ends) has its own control in it, and is found by its own words too."""
    found: list[Place] = []
    for shown in pages:
        fields = sections.fields_of(shown.section, kind)
        for group, members in grouped(shown.section, fields):
            for f in members:
                if (shown.only and f.key not in shown.only) or f.key in shown.without:
                    continue
                if not f.editable:
                    continue
                paired = next((m for m in members if m.meta.pair == f.key), None)
                group_title = shown.group or group.title
                found.append(
                    Place(
                        key=f"{shown.section}.{f.key}",
                        id=f.id,
                        label=f.meta.label,
                        help=f.meta.help or (paired.meta.help if paired else ""),
                        page=shown.page,
                        page_title=shown.title,
                        group=group_title,
                        level=_level(group) if shown.level is None else shown.level,
                        anchor=shown.anchor,
                    )
                )
    return tuple(found)


def fold(text: str) -> str:
    """Text as a search compares it: lower case, no accents, "_" as a space (the browser's
    script folds the same way)."""
    plain = unicodedata.normalize("NFKD", text)
    plain = "".join(c for c in plain if not unicodedata.combining(c))
    return plain.casefold().replace("_", " ")


def search(found: tuple[Place, ...], query: str) -> list[Place]:
    """The places whose label, key, group, page or help holds every word of ``query``,
    best first: words in the label count most, then in the key, the group or page, the
    help. A label that starts with the query comes first."""
    words = fold(query).split()
    if not words:
        return []
    whole = " ".join(words)
    scored = []
    for order, place in enumerate(found):
        label, key = fold(place.label), fold(place.key)
        group, help_ = fold(f"{place.group} {place.page_title}"), fold(place.help)
        score = 0
        for word in words:
            if word in label:
                score += 8
            elif word in key:
                score += 6
            elif word in group:
                score += 3
            elif word in help_:
                score += 1
            else:
                break
        else:
            if label.startswith(whole):
                score += 20
            scored.append((-score, order, place))
    return [place for _, _, place in sorted(scored, key=lambda item: item[:2])]


def index(found: tuple[Place, ...], prefix: str) -> list[dict[str, str | int]]:
    """The places as the sidebar's script reads them (short keys: the list is sent once)."""
    return [
        {
            "l": place.label,
            "k": place.key,
            "h": place.help,
            "g": place.group,
            "p": place.page_title,
            "w": place.where,
            "u": place.url(prefix),
        }
        for place in found
    ]

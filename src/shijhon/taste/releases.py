"""How a new release ranks for a person (``new_releases.py`` saves it; the apps' newest
list, the dashboard and ``get_new_releases`` show it)::

    score = affinity(artist) x role x version x freshness x repeat

- **role**, from the release's credit and title: 1.0 when the followed artist is the whole
  credit, 0.85 when first in a joint credit, 0.7 later in one, 0.3 when only featured
  ("feat."/"with" in the title or after "feat." in the credit), 0.5 when the credit names
  them otherwise.
- **version**: 0.6 when the title marks a version of another release (a remix, live,
  piano, sped up ... in its brackets or dash suffix), else 1.0.
- **freshness**: linear from 1.0 on the release day to 0.6 at the end of the window.
- **repeat**: the releases reached through the same artist are taken in score order; the
  second counts 0.8, the third 0.64, and so on.
- A release reached through several followed artists takes the best of their scores.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date

from shijhon.matching.normalize import credit_names, featured_names, fold
from shijhon.taste.tuning import FRESH_FLOOR, REPEAT, ROLE, VERSION, VERSION_WORDS

_TITLE_FEATURED = re.compile(
    r"[\(\[]\s*(?:feat\.?|featuring|ft\.?|with)\s+([^\)\]]+)[\)\]]", re.IGNORECASE
)
_QUALIFIER = re.compile(r"[\(\[]([^\)\]]*)[\)\]]")
_DASH_SUFFIX = re.compile(r"\s+[-\u2013\u2014]\s+(.+)$")
_WORD = re.compile(r"[\w']+")
ROLE_WORDS = {
    "lead": "leads it",
    "first": "first of a joint credit",
    "co": "in a joint credit",
    "featured": "only featured",
    "unclear": "credit unclear",
}


def role(name: str, credit: str, title: str) -> str:
    """The followed artist's role on a release: lead, first, co, featured or unclear."""
    folded = fold(name)
    if fold(credit) == folded:
        return "lead"
    groups = featured_names(credit) or [credit]
    main = credit_names(groups[0])
    if fold(groups[0]) == folded or (main and fold(main[0]) == folded):
        return "lead" if len(main) <= 1 or fold(groups[0]) == folded else "first"
    if folded in {fold(n) for n in main}:
        return "co"
    guests = {fold(n) for g in groups[1:] for n in credit_names(g)} | {fold(g) for g in groups[1:]}
    if folded in guests:
        return "featured"
    for found in _TITLE_FEATURED.finditer(title):
        if folded in {fold(n) for n in credit_names(found.group(1))} | {fold(found.group(1))}:
            return "featured"
    if folded and folded in fold(credit):
        return "co"
    return "unclear"


def is_version(title: str) -> bool:
    """Whether a release's title marks a version of another release: a version word
    (``VERSION_WORDS``) in a bracket or the dash suffix, credits aside."""
    text = _TITLE_FEATURED.sub(" ", title)
    qualifiers = [found.group(1) for found in _QUALIFIER.finditer(text)]
    if suffix := _DASH_SUFFIX.search(_QUALIFIER.sub(" ", text)):
        qualifiers.append(suffix.group(1))
    for qualifier in qualifiers:
        words = set(_WORD.findall(qualifier.casefold()))
        if "original" not in words and words & VERSION_WORDS:
            return True
    return False


def freshness(day: date, today: date, window: int) -> float:
    """1.0 on the release day, falling linearly to ``FRESH_FLOOR`` at ``window`` days; a
    release dated ahead counts as fresh."""
    age = max(0, (today - day).days)
    return 1.0 - (1.0 - FRESH_FLOOR) * min(age, window) / max(window, 1)


@dataclass(frozen=True)
class Ranked:
    """One saved release's ranking for a person."""

    ref: str
    artist_id: str  # the followed artist it is ranked through
    role: str
    base: float  # affinity x role x version
    score: float = 0.0  # base x freshness x repeat, for one day
    reason: str = ""


def candidate(
    ref: str, artist_id: str, name: str, credit: str, title: str, affinity: float, why: str
) -> Ranked:
    """A release as reached through one followed artist (``why``: the artist's reason)."""
    found = role(name, credit, title)
    words = f"{why}, {ROLE_WORDS[found]}" if why else ROLE_WORDS[found].capitalize()
    factor = ROLE[found]
    if is_version(title):
        factor *= VERSION
        words += ", a version of another release"
    return Ranked(ref, artist_id, found, round(affinity * factor, 4), reason=words)


def rank(
    candidates: Iterable[Ranked],
    days: Mapping[str, date],
    today: date,
    window: int,
    order: Mapping[str, int] | None = None,
) -> list[Ranked]:
    """Each release once (the best of its candidates), scored for ``today`` with repeat
    damping, best first (ties: ``order``, the newest first by default)."""
    best: dict[str, Ranked] = {}
    for item in candidates:
        day = days.get(item.ref)
        if day is None:
            continue
        scored = replace(item, score=item.base * freshness(day, today, window))
        known = best.get(item.ref)
        if known is None or scored.score > known.score:
            best[item.ref] = scored
    position = order or {
        ref: n for n, ref in enumerate(sorted(best, key=lambda r: (-days[r].toordinal(), r)))
    }

    def key(item: Ranked) -> tuple[float, int, str]:
        return (-item.score, position.get(item.ref, 0), item.ref)

    ordered = sorted(best.values(), key=key)
    seen: defaultdict[str, int] = defaultdict(int)
    damped = []
    for item in ordered:
        damped.append(replace(item, score=round(item.score * REPEAT ** seen[item.artist_id], 4)))
        seen[item.artist_id] += 1
    return sorted(damped, key=key)

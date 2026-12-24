"""Whether a catalog's list of artists is exactly what a file's joined artist text says.

A file that names several artists in one text ("Lumen Vale, Orrin Pike") gets the list
only when the catalog's names, in the catalog's order or another (``listed_in_any_order``:
"Orrin Pike & Lumen Vale" lists that text too, in the text's order), consume that whole
text from left to right, with nothing but separators between them: ``,`` ``&`` ``;``
``/`` ``+`` and the words "and", "x" and "with", and spaces. Letter case, Unicode
compatibility forms and runs of spaces aside; an escaped comma ("Tyler Quill\\, The
Maker") is a comma. The text is never split on its own: "Tyler Quill, The Maker & Kali
Fen" is two artists only for a catalog that names "Tyler Quill, The Maker" and "Kali Fen".
The one exception is ``split``: a proposal the dashboard shows an administrator, who
confirms it or not (owner, 2026-12-06).

Nothing else counts: at least two distinct names, none of them "Various Artists"; nothing
left over (a featured artist the text does not name, or a name in another script, is no
match); no separator alone between two names that are not there. What is written is the
file's own spelling of each name, as its text has it (a run of spaces one space).
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from itertools import permutations

# Separators between two names: punctuation (also without spaces around it) and words
# (between spaces).
_PUNCTUATION = frozenset(",&;/+")
_WORDS = ("and", "x", "with")
_ESCAPED = re.compile(r"\\([,;&/+])")
_NOT_ARTISTS = frozenset({"variousartists"})


def _unescaped(text: str) -> str:
    return _ESCAPED.sub(r"\1", unicodedata.normalize("NFC", text))


def _folded(text: str) -> tuple[str, list[int]]:
    """The text compared (each character in its compatibility form, case folded, any run
    of spaces one space) and, for each of its characters, the index of the character of
    ``text`` it comes from."""
    out: list[str] = []
    origin: list[int] = []
    for index, ch in enumerate(text):
        if ch.isspace():
            if out and out[-1] != " ":
                out.append(" ")
                origin.append(index)
            continue
        for piece in unicodedata.normalize("NFKC", ch).casefold():
            out.append(" " if piece.isspace() else piece)
            origin.append(index)
    while out and out[-1] == " ":
        out.pop()
        origin.pop()
    return "".join(out), origin


def _key(name: str) -> str:
    return "".join(ch for ch in _folded(_unescaped(name))[0] if ch.isalnum())


def _starts(text: str, at: int) -> list[int]:
    """Where the next name may start after the separators (and spaces) from ``at``: every
    place past at least one separator that is not a space (a name may itself begin with a
    separator's character: "+44"); none without a separator (spaces alone are none)."""
    positions: list[int] = []
    position, seen = at, False
    while position < len(text):
        ch = text[position]
        if seen and ch != " " and position not in positions:
            positions.append(position)
        if ch == " ":
            position += 1
            continue
        if ch in _PUNCTUATION:
            position, seen = position + 1, True
            continue
        word = next(
            (
                w
                for w in _WORDS
                if text.startswith(w, position)
                and position > 0
                and text[position - 1] == " "
                and position + len(w) < len(text)
                and text[position + len(w)] == " "
            ),
            None,
        )
        if word is None:
            break
        position, seen = position + len(word), True
    if seen and position < len(text) and text[position] != " " and position not in positions:
        positions.append(position)
    return positions


def _ends_name(text: str, at: int) -> bool:
    """Whether a name may end before ``at``: the text ends, or a space or a punctuation
    separator follows."""
    return at == len(text) or text[at] == " " or text[at] in _PUNCTUATION


def listed(text: str, names: Sequence[str]) -> list[str] | None:
    """The file's own spelling of each of the catalog's ``names`` when they are exactly
    its joined artist ``text`` (module docstring); else None."""
    wanted = [_folded(_unescaped(n).strip())[0] for n in names]
    keys = [_key(n) for n in names]
    if (
        len(wanted) < 2
        or not all(wanted)
        or not all(keys)
        or len(set(keys)) != len(keys)
        or _NOT_ARTISTS.intersection(keys)
    ):
        return None
    original = _unescaped(text)
    folded, origin = _folded(original)

    def consume(index: int, position: int) -> list[str] | None:
        name = wanted[index]
        end = position + len(name)
        if not folded.startswith(name, position) or not _ends_name(folded, end):
            return None
        spelled = " ".join(original[origin[position] : origin[end - 1] + 1].split())
        if index == len(wanted) - 1:
            return [spelled] if end == len(folded) else None
        for start in _starts(folded, end):
            rest = consume(index + 1, start)
            if rest is not None:
                return [spelled, *rest]
        return None

    return consume(0, 0) if folded else None


# Up to how many names another order is tried (6! orders at most).
ANY_ORDER_NAMES = 6


def listed_in_any_order(text: str, names: Sequence[str]) -> list[str] | None:
    """``listed``, with the catalog's names in its order or, failing that, in another: the
    file's spelling in the text's order (a catalog that says "B & A" for "A, B")."""
    found = listed(text, names)
    if found is not None or len(names) > ANY_ORDER_NAMES:
        return found
    for order in permutations(names):
        found = listed(text, order)
        if found is not None:
            return found
    return None


def one_of(text: str, name: str) -> bool:
    """Whether ``name`` is one of several names in a joined artist ``text``, not all of
    it: at its start or after a separator, and followed by its end or a separator ("Ak3k"
    in "do not resurrect, Ak3k"; not "Ash" in "Ashen Vale & Bell")."""
    return _place(_folded(_unescaped(text))[0], name) is not None


def split_around(text: str, name: str) -> list[str] | None:
    """A joined artist ``text`` cut around one of its names (``one_of``) and nowhere else:
    the text before that name and the text after it are one name each, the separators
    between them dropped ("Lumen Vale & Orrin Pike" around "Lumen Vale": Lumen Vale,
    Orrin Pike; "Kali Fen, Salt, Ash & Ember" around "Kali Fen": Kali Fen, "Salt, Ash &
    Ember"). The text's own spelling of each, in its order. None when ``name`` is not
    one of several names in it - also when it is the whole text."""
    original = _unescaped(text)
    folded, origin = _folded(original)
    found = _place(folded, name)
    if found is None:
        return None
    start, end = origin[found[0]], origin[found[1] - 1] + 1
    parts = [_before(original[:start]), original[start:end], _after(original[end:])]
    names = [" ".join(p.split()) for p in parts if p.strip()]
    keys = [_key(n) for n in names]
    if len(names) < 2 or not all(keys) or len(set(keys)) != len(keys):
        return None
    return names


_RUN_WORD = re.compile(r"^\s+(?:and|x|with)\s+$", re.I)


def _before(text: str) -> str:
    """The name before a separator run (``split_around``): spaces and punctuation dropped
    from its end, or one separator word between spaces alone ("Ash x "): a word beside
    punctuation stays in its name ("Malcolm Ivo X & ")."""
    trimmed = text.rstrip(" \t" + "".join(_PUNCTUATION)).rstrip()
    if trimmed != text.rstrip():
        return trimmed
    words = text.rstrip().rsplit(None, 1)
    if len(words) == 2 and _RUN_WORD.fullmatch(f" {words[1]} "):
        return words[0]
    return text


def _after(text: str) -> str:
    """The name after a separator run (``split_around``): spaces and punctuation dropped
    from its start - but not a punctuation character beginning the name after a space
    ("& +44") -, or one separator word between spaces alone (" x Bell"): a word beside
    punctuation stays in its name ("& X Ambassadors")."""
    index, seen = 0, False
    while index < len(text):
        ch = text[index]
        if ch.isspace():
            index += 1
        elif ch in _PUNCTUATION:
            if seen and text[index - 1].isspace() and text[index + 1 : index + 2].isalnum():
                break  # (a name that begins with it: "+44")
            index, seen = index + 1, True
        else:
            break
    if seen:
        return text[index:]
    words = text.split(None, 1)
    if len(words) == 2 and _RUN_WORD.fullmatch(f" {words[0]} ") and text[:1].isspace():
        return words[1]
    return text


def _place(folded: str, name: str) -> tuple[int, int] | None:
    """Where ``name`` is one of several names in a folded joined text (``one_of``): its
    first such place, from its first character to past its last; None when it is not
    (``_folded`` leaves no space at either end)."""
    wanted = _folded(_unescaped(name).strip())[0]
    if not wanted or wanted == folded:
        return None
    start = folded.find(wanted)
    while start >= 0:
        before, rest = folded[:start].rstrip(), folded[start + len(wanted) :]
        follows = rest.lstrip()
        opened = (
            not before
            or before[-1] in _PUNCTUATION
            or any(before == word or before.endswith(" " + word) for word in _WORDS)
        )
        closed = (
            not rest
            or follows[:1] in _PUNCTUATION
            or (rest[:1] == " " and any(follows.startswith(w + " ") for w in _WORDS))
        )
        if opened and closed and (before or follows):
            return start, start + len(wanted)
        start = folded.find(wanted, start + 1)
    return None


def maybe_joined(text: str) -> bool:
    """Whether an artist text may name several artists: a separator between two words of
    it (``listed`` decides)."""
    folded, _ = _folded(_unescaped(text))
    return any(
        (folded[position] == " " or folded[position] in _PUNCTUATION)
        and folded[:position].strip()
        and _starts(folded, position)
        for position in range(1, len(folded))
    )


# Up to how many names, and how long a text, ``split`` proposes a list for.
SPLIT_NAMES = 20
SPLIT_TEXT = 1000


def split(text: str) -> list[str] | None:
    """A joined artist ``text`` cut at each of its separators, the text's own spelling of
    each name in its order ("Lumen Vale, Orrin Pike & Kali Fen": three names). An escaped
    separator ("Tyler Quill\\, The Maker") stays in its name, and so does one that begins
    a name right after another separator ("Ash & +44"). None when it has none, when the
    names would not count for ``listed`` (fewer than two distinct names, "Various
    Artists"), or for more than ``SPLIT_NAMES`` names or ``SPLIT_TEXT`` characters. Only a
    proposal: a band's name ("Salt, Ash & Ember") is cut too."""
    if len(text) > SPLIT_TEXT:
        return None
    raw = unicodedata.normalize("NFC", text)
    chars: list[tuple[str, bool]] = []  # each character, and whether it was escaped
    index = 0
    while index < len(raw):
        if raw[index] == "\\" and raw[index + 1 : index + 2] in _PUNCTUATION:
            chars.append((raw[index + 1], True))
            index += 2
        else:
            chars.append((raw[index], False))
            index += 1
    count = len(chars)

    def word(at: int) -> int:
        """The length of a separator word at ``at``, between spaces (0: none)."""
        for candidate in _WORDS:
            end = at + len(candidate)
            piece = chars[at:end]
            if (
                at > 0
                and chars[at - 1][0].isspace()
                and end < count
                and chars[end][0].isspace()
                and not any(escaped for _, escaped in piece)
                and "".join(c for c, _ in piece).casefold() == candidate
            ):
                return len(candidate)
        return 0

    def separator(at: int) -> bool:
        ch, escaped = chars[at]
        return (ch in _PUNCTUATION and not escaped) or word(at) > 0

    names: list[str] = []
    current: list[str] = []
    index = 0
    while index < count:
        if not ("".join(current).strip() and separator(index)):
            current.append(chars[index][0])
            index += 1
            continue
        seen = False
        while index < count:  # (the separators, and the spaces between them)
            ch, escaped = chars[index]
            if ch.isspace():
                index += 1
            elif ch in _PUNCTUATION and not escaped:
                if (
                    seen
                    and chars[index - 1][0].isspace()
                    and index + 1 < count
                    and chars[index + 1][0].isalnum()
                ):
                    break  # (a name that begins with it: "+44")
                index, seen = index + 1, True
            elif length := word(index):
                index, seen = index + length, True
            else:
                break
        names.append(" ".join("".join(current).split()))
        current = []
        if len(names) > SPLIT_NAMES:
            return None
    names.append(" ".join("".join(current).split()))
    if not 2 <= len(names) <= SPLIT_NAMES:
        return None
    keys = [_key(n) for n in names]
    if not all(keys) or len(set(keys)) != len(keys) or _NOT_ARTISTS.intersection(keys):
        return None
    return names if listed(text, names) == names else None

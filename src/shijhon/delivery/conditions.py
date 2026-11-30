"""A request's preconditions, evaluated against the file an answer is of.

One evaluator for every answer Shijhon gives of a file of its own - an add-on's audio in
final form or as it is, a joined DASH file, the audio it holds of a play, a HEAD and a
range from byte zero alike - in the order HTTP gives them (RFC 9110, 13.2.2), once the
file is chosen and before its range is looked at:

1. ``If-Match`` (strong comparison); without it, ``If-Unmodified-Since``;
2. ``If-None-Match`` (weak comparison, ``*`` included): a match is "not modified" for GET
   and HEAD, and a failed precondition for any other method; without it,
   ``If-Modified-Since``;
3. ``If-Range``, on a request with a range: when it does not name the file (another tag, a
   weak one, a date), the range is not looked at - the whole file is the answer;
4. the range - also one that cannot be met: 416 is the answer only to a request whose
   conditions let it get that far.

These files have a strong entity tag at most and no modification date (only Navidrome's
answers carry one), so the two date conditions say nothing of them and are passed over, as
HTTP has it for a resource without a date; a date in ``If-Range`` names none of them.

A condition that lists entity tags may come in several field lines, which are one list
(RFC 9110, 5.3); the same reading of them chooses the file a request names
(``named_strong``) and evaluates it.

What an add-on is asked by (the ``If-Match`` Shijhon sends it for its own file) is another
matter and stays with the requests to it.
"""

from __future__ import annotations

import re
from typing import Any

from shijhon.proxy.params import header

PROCEED = "proceed"  # the range, or the whole file when none is asked for
WHOLE = "whole"  # the whole file, whatever range is asked for (``If-Range`` failed)
NOT_MODIFIED = "not modified"  # 304: the app has this file
FAILED = "failed"  # 412

# An entity tag: opaque text in quotes (RFC 9110, 8.8.3: any byte from "!" on but the
# quote and DEL), weak when "W/" stands before it.
_ENTITY_TAG = re.compile(r'(W/)?("[\x21\x23-\x7e\x80-\xff]*")')
OWN = '"sf-'  # how the entity tags Shijhon makes itself begin (a file in final form)
_LISTS = (b"if-match", b"if-none-match")


def strong(tag: str | None) -> str | None:
    """A strong entity tag, or None."""
    return tag if tag and _ENTITY_TAG.fullmatch(tag) and not tag.startswith("W/") else None


def response_tag(headers: Any) -> str | None:
    """The strong entity tag an answer has (its ``headers``: ``httpx.Headers``), or None:
    read as a request's conditions are - each byte one character, whatever text it may
    be -, so that a tag passed on and named again compares as the bytes it is."""
    for name, value in headers.raw:
        if name.lower() == b"etag":
            return strong(value.decode("latin-1").strip())
    return None


def wire(tag: str) -> bytes:
    """An entity tag as it is sent: the bytes it was read from."""
    return tag.encode("latin-1", "replace")


def fields(headers: list[tuple[bytes, bytes]], name: bytes) -> str:
    """All field lines of a list-valued header, as the one list they are."""
    found = [value.decode("latin-1").strip() for key, value in headers if key.lower() == name]
    return ", ".join(value for value in found if value)


def listed(headers: list[tuple[bytes, bytes]], name: bytes) -> tuple[bool, list[tuple[bool, str]]]:
    """What a condition lists: whether "*" (any file) is among it, and its entity tags -
    (weak, opaque tag) each."""
    value = fields(headers, name)
    tags = [(bool(weak), tag) for weak, tag in _ENTITY_TAG.findall(value)]
    rest = _ENTITY_TAG.sub("", value)
    return "*" in [member.strip() for member in rest.split(",")], tags


def named_strong(headers: list[tuple[bytes, bytes]]) -> frozenset[str]:
    """The files a request names by their strong entity tags (``If-Range``,
    ``If-None-Match``, ``If-Match``): what the app holds of the song - a browser's cache
    asks for the rest of a file so, with the tag its first answer gave. Weak ones tell no
    bytes."""
    found = {tag for name in _LISTS for weak, tag in listed(headers, name)[1] if not weak}
    if_range = header(headers, b"if-range").strip()
    if strong(if_range):
        found.add(if_range)
    return frozenset(found)


def mentioned(headers: list[tuple[bytes, bytes]]) -> frozenset[str]:
    """Every entity tag a request's conditions list, weak ones too (as their opaque
    tags): what the request speaks of - which is more than the files it names by their
    bytes (``named_strong``)."""
    found = {tag for name in _LISTS for _, tag in listed(headers, name)[1]}
    found |= {tag for _, tag in _ENTITY_TAG.findall(header(headers, b"if-range").strip())}
    return frozenset(found)


def dated(headers: list[tuple[bytes, bytes]]) -> bool:
    """Whether a date condition of the request applies (none stands in for it): it speaks
    of a file with a modification date - Navidrome's."""
    if header(headers, b"if-unmodified-since") and not fields(headers, b"if-match"):
        return True
    if header(headers, b"if-modified-since") and not fields(headers, b"if-none-match"):
        return True
    if_range = header(headers, b"if-range").strip()
    return bool(if_range) and not _ENTITY_TAG.fullmatch(if_range)


def conditional(headers: list[tuple[bytes, bytes]]) -> bool:
    """Whether the request has a condition that is evaluated here."""
    if fields(headers, b"if-match") or fields(headers, b"if-none-match"):
        return True
    return bool(header(headers, b"if-range").strip())


def evaluate(
    headers: list[tuple[bytes, bytes]], tag: str | None, *, ranged: bool, method: str = "GET"
) -> str:
    """How a request with these headers is answered from a file whose strong entity tag
    is ``tag`` (None: it has none). ``ranged``: the request asks for a range."""
    if fields(headers, b"if-match"):
        anything, tags = listed(headers, b"if-match")
        if not anything and (tag is None or tag not in {found for weak, found in tags if not weak}):
            return FAILED
    if fields(headers, b"if-none-match"):
        anything, tags = listed(headers, b"if-none-match")
        if anything or (tag is not None and tag in {found for _, found in tags}):
            return NOT_MODIFIED if method.upper() in ("GET", "HEAD") else FAILED
    if_range = header(headers, b"if-range").strip()
    if ranged and if_range and (tag is None or if_range != tag):
        return WHOLE  # (another file's tag, a weak one, or a date)
    return PROCEED

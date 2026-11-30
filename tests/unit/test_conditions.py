"""A request's preconditions against the file an answer is of (``delivery/conditions.py``):
evaluated in HTTP's order (RFC 9110, 13.2.2), the same for every answer."""

from __future__ import annotations

import httpx
import pytest

from shijhon.delivery import conditions
from shijhon.delivery.conditions import (
    FAILED,
    NOT_MODIFIED,
    PROCEED,
    WHOLE,
    dated,
    evaluate,
    named_strong,
    strong,
)

TAG = '"sf-0123456789abcdef"'
DATE = "Wed, 21 Oct 2015 07:28:00 GMT"


def headers(**given: str) -> list[tuple[bytes, bytes]]:
    return [(k.replace("_", "-").encode(), v.encode()) for k, v in given.items()]


@pytest.mark.parametrize(
    ("given", "ranged", "verdict"),
    [
        ({}, False, PROCEED),
        ({}, True, PROCEED),
        # If-Match: a strong comparison; "*" is any file there is.
        ({"if_match": TAG}, True, PROCEED),
        ({"if_match": f'"other", {TAG}'}, False, PROCEED),
        ({"if_match": "*"}, False, PROCEED),
        ({"if_match": '"other"'}, False, FAILED),
        ({"if_match": f"W/{TAG}"}, True, FAILED),
        # If-None-Match: a weak comparison; 304 for the GET and HEAD answered here.
        ({"if_none_match": TAG}, False, NOT_MODIFIED),
        ({"if_none_match": f"W/{TAG}"}, True, NOT_MODIFIED),
        ({"if_none_match": f'"other", W/{TAG}'}, True, NOT_MODIFIED),
        ({"if_none_match": "*"}, True, NOT_MODIFIED),
        ({"if_none_match": '"other"'}, True, PROCEED),
        # If-Match comes first; If-None-Match before If-Range.
        ({"if_match": '"other"', "if_none_match": TAG}, True, FAILED),
        ({"if_match": TAG, "if_none_match": TAG}, True, NOT_MODIFIED),
        ({"if_none_match": TAG, "if_range": '"other"'}, True, NOT_MODIFIED),
        # If-Range: only with a range; a tag that is not this file's, a weak one or a date
        # gives the whole file.
        ({"if_range": TAG}, True, PROCEED),
        ({"if_range": '"other"'}, True, WHOLE),
        ({"if_range": f"W/{TAG}"}, True, WHOLE),
        ({"if_range": DATE}, True, WHOLE),
        ({"if_range": '"other"'}, False, PROCEED),
        # Dates say nothing of a file without one; and never beside the tag condition
        # they stand in for.
        ({"if_unmodified_since": DATE}, True, PROCEED),
        ({"if_modified_since": DATE}, False, PROCEED),
        ({"if_match": '"other"', "if_unmodified_since": DATE}, True, FAILED),
    ],
)
def test_conditions_in_their_order(given: dict[str, str], ranged: bool, verdict: str) -> None:
    assert evaluate(headers(**given), TAG, ranged=ranged) == verdict


def test_a_file_without_a_tag() -> None:
    assert evaluate(headers(if_match=TAG), None, ranged=False) == FAILED
    assert evaluate(headers(if_match="*"), None, ranged=False) == PROCEED
    assert evaluate(headers(if_none_match=TAG), None, ranged=True) == PROCEED
    assert evaluate(headers(if_none_match="*"), None, ranged=True) == NOT_MODIFIED
    assert evaluate(headers(if_range=TAG), None, ranged=True) == WHOLE


def test_which_requests_speak_of_a_dated_file() -> None:
    assert dated(headers(if_unmodified_since=DATE))
    assert dated(headers(if_modified_since=DATE))
    assert dated(headers(if_range=DATE))
    assert not dated(headers(if_range=TAG))
    assert not dated(headers(if_match=TAG, if_unmodified_since=DATE))
    assert not dated(headers(if_none_match=TAG, if_modified_since=DATE))
    assert not dated(headers())


def test_a_strong_tag() -> None:
    assert strong(TAG) == TAG
    assert strong(f"W/{TAG}") is None and strong("") is None and strong(None) is None


def test_a_list_in_several_field_lines_is_one_list() -> None:
    """A stale tag in the first ``If-Match`` line and the file's in the second is the
    file's being named (RFC 9110, 5.3) - for the answer as for choosing the file."""
    split = [(b"if-match", b'"stale"'), (b"If-Match", TAG.encode())]
    assert evaluate(split, TAG, ranged=True) == PROCEED
    split = [(b"if-none-match", b'"stale"'), (b"if-none-match", f"W/{TAG}".encode())]
    assert evaluate(split, TAG, ranged=True) == NOT_MODIFIED
    assert named_strong([(b"if-match", b'"a"'), (b"if-match", b'"b", W/"c"')]) == {'"a"', '"b"'}
    assert named_strong(headers(if_range=TAG, if_none_match='"x"')) == {TAG, '"x"'}
    assert named_strong(headers(if_range=DATE)) == frozenset()


def test_a_match_of_if_none_match_fails_a_request_that_is_no_get() -> None:
    for given in ({"if_none_match": TAG}, {"if_none_match": "*"}):
        assert evaluate(headers(**given), TAG, ranged=False, method="POST") == FAILED
        assert evaluate(headers(**given), TAG, ranged=False, method="HEAD") == NOT_MODIFIED
    assert evaluate(headers(if_none_match='"other"'), TAG, ranged=False, method="POST") == PROCEED


def test_a_tag_may_hold_any_byte_but_the_quote() -> None:
    odd = '"sf-\xe9\xff!"'
    assert strong(odd) == odd
    assert evaluate([(b"if-match", odd.encode("latin-1"))], odd, ranged=False) == PROCEED


def test_every_tag_a_request_lists_is_what_it_speaks_of_weak_ones_too() -> None:
    """Whether a request speaks of a file Shijhon made is read off every tag its
    conditions list; which file it names by its bytes, off the strong ones alone."""
    listed = [
        (b"if-none-match", b'W/"sf-abc", "other"'),
        (b"if-match", b'"third"'),
        (b"if-range", b'W/"sf-def"'),
    ]
    assert conditions.mentioned(listed) == {'"sf-abc"', '"other"', '"third"', '"sf-def"'}
    assert conditions.named_strong(listed) == {'"other"', '"third"'}
    assert conditions.mentioned([(b"range", b"bytes=0-1")]) == frozenset()
    assert conditions.mentioned([(b"if-range", b"Wed, 21 Oct 2026 07:28:00 GMT")]) == frozenset()


def test_an_answers_tag_is_read_and_sent_as_the_bytes_it_is() -> None:
    """An add-on's entity tag may hold bytes beyond ASCII: read as a request's are (each
    byte a character), so that it compares with what an app names again, and sent on
    as the same bytes - whatever text they might be taken for."""
    for raw in (b'"caf\xe9-1"', b'"caf\xc3\xa9-1"', b'"plain"'):
        answered = httpx.Headers([(b"ETag", raw), (b"Content-Type", b"audio/test")])
        tag = conditions.response_tag(answered)
        assert tag is not None and conditions.wire(tag) == raw
        named = [(b"if-none-match", raw)]
        assert conditions.evaluate(named, tag, ranged=False) == conditions.NOT_MODIFIED
    assert conditions.response_tag(httpx.Headers([(b"ETag", b'W/"weak"')])) is None
    assert conditions.response_tag(httpx.Headers([(b"ETag", b"unquoted")])) is None
    assert conditions.response_tag(httpx.Headers({"content-type": "audio/test"})) is None

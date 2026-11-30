"""The files a request names by entity tag (``delivery/intercept.py``): strong tags of
``If-Range``, ``If-None-Match`` and ``If-Match``; weak tags, dates and ``*`` name none."""

from __future__ import annotations

import pytest

from shijhon.delivery.intercept import named_files
from shijhon.proxy.params import RestCall


def call(*headers: tuple[str, str]) -> RestCall:
    sent = [(key.encode(), value.encode()) for key, value in headers]
    return RestCall.build("stream", "GET", b"/rest/stream", b"id=1", sent, None)


@pytest.mark.parametrize(
    ("headers", "named"),
    [
        ((), set()),
        ((("Range", "bytes=5-"),), set()),
        ((("If-None-Match", '"a1"'),), {'"a1"'}),
        ((("if-range", '"a,b"'),), {'"a,b"'}),
        ((("If-Match", '"one", "two"'),), {'"one"', '"two"'}),
        ((("If-None-Match", 'W/"weak", "strong"'),), {'"strong"'}),
        ((("If-None-Match", 'W/"weak"'),), set()),
        ((("If-None-Match", "*"),), set()),
        ((("If-Range", "Wed, 25 Nov 2026 17:55:46 GMT"),), set()),
        ((("If-Modified-Since", "Wed, 25 Nov 2026 17:55:46 GMT"),), set()),
        ((("If-Range", '"x"'), ("If-None-Match", '"y"')), {'"x"', '"y"'}),
        ((("ETag", '"not-a-condition"'),), set()),
    ],
)
def test_the_strong_entity_tags_a_request_names(
    headers: tuple[tuple[str, str], ...], named: set[str]
) -> None:
    assert named_files(call(*headers)) == named

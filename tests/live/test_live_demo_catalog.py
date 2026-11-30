"""The demo catalog against the real Internet Archive (opt-in: ``uv run pytest -m live -s``;
``SHIJHON_LIVE_DEMO_SEARCH`` names another term than "ambient").

A handful of requests, as an installation's first minutes make them: one search, the
first album with its tracks, one artist, one audio link and the first bytes of that audio.
It checks what the code relies on of the Archive - the answers' shape, a license on every
release, a length on every track, ranges and a strong entity tag on the audio - and prints
counts, formats and timings.
"""

from __future__ import annotations

import os
import time

import anyio
import httpx
import pytest

from shijhon.delivery import inprocess
from shijhon.delivery.netpolicy import Reach, policy_client, system_resolver
from shijhon.demo import ADDRESS
from shijhon.demo.addon import DemoAddon
from shijhon.demo.archive import license_of

pytestmark = pytest.mark.live
TERM = os.environ.get("SHIJHON_LIVE_DEMO_SEARCH", "ambient")


def test_the_real_archive_answers_as_the_demo_catalog_reads_it() -> None:
    async def main() -> None:
        # Served and asked as Shijhon serves and asks it, the audio fetched as any
        # add-on's link is.
        demo = DemoAddon()
        served = inprocess.Served(system_resolver)

        async def listed() -> bool:
            return True

        stop = served.serve(ADDRESS, demo.app, listed=listed)
        add_on = policy_client(Reach.PUBLIC, timeout=30.0, resolver=served)
        add_on.base_url = httpx.URL(ADDRESS)
        archive = policy_client(Reach.PUBLIC, timeout=30.0)
        try:
            started = time.monotonic()
            found = (await add_on.get("/search", params={"q": TERM, "limit": 10})).json()
            print(
                f"search: {len(found['albums'])} albums, {len(found['tracks'])} tracks,"
                f" {len(found['artists'])} artists in {time.monotonic() - started:.2f}s"
            )
            assert found["albums"] and found["tracks"]
            for item in found["albums"]:
                assert item["license"] and license_of(item["licenseUrl"]) is not None
                assert item["sourceUrl"].startswith("https://archive.org/details/")
            own = found["tracks"][0]["album"]["id"]
            album = (await add_on.get(f"/album/{own}")).json()
            print(f"album: {len(album['tracks'])} tracks, {album['license']}")
            assert album["tracks"] and all(t["durationMs"] > 0 for t in album["tracks"])
            artist = (await add_on.get(f"/artist/{found['artists'][0]['id']}")).json()
            print(f"artist: {len(artist['albums'])} albums, {len(artist['topTracks'])} top tracks")
            stream = (await add_on.get(f"/stream/{album['tracks'][0]['id']}")).json()
            assert stream["url"].startswith("https://archive.org/download/")
            started = time.monotonic()
            headers = {"range": "bytes=0-65535"}
            async with archive.stream("GET", stream["url"], headers=headers) as audio:
                first = await audio.aread()
            print(
                f"audio: {stream['format']}, HTTP {audio.status_code},"
                f" {audio.headers.get('content-type')}, {len(first)} bytes"
                f" in {time.monotonic() - started:.2f}s"
            )
            assert audio.status_code == 206 and len(first) == 65536
            assert audio.headers.get("etag", "W/").startswith('"')
            sent = demo.archive.requests
            await add_on.get("/search", params={"q": TERM, "limit": 10})
            await add_on.get(f"/album/{own}")
            assert demo.archive.requests == sent  # (kept: the second look asks nothing)
            print(f"requests to the Archive: {sent}")
        except httpx.HTTPError as exc:
            pytest.skip(f"the Internet Archive was not reachable ({type(exc).__name__})")
        finally:
            await add_on.aclose()
            await archive.aclose()
            await demo.aclose()
            stop()

    anyio.run(main)

"""Look up a song without inferring which mix, if any, the listener played it from."""

import html
import json
import re
from datetime import UTC, datetime

from shijhon.playlists.model import Definition, Track
from tests.acceptance.test_discovery_pages import listeners as listeners
from tests.acceptance.test_G_new_releases import Scene
from tests.acceptance.test_G_new_releases import scene as scene
from tests.acceptance.test_song_controls import links

DAY = "since=2026-03-29&through=2026-03-29&start_zone=-60&end_zone=-120"
START = int(datetime(2026, 3, 28, 23, tzinfo=UTC).timestamp())


def test_plays_and_publications_are_separate_private_and_searchable(scene: Scene, listeners):
    mine, other = listeners
    service = scene.world.services.playlists
    assert service
    assert 'href="/shijhon/home/history"' in mine.get("home").text

    async def seed():
        store = service.repo.store
        row = await store.fetchone(
            "SELECT song_id,artist,title,album FROM collection_tracks"
            " WHERE library_id=? AND present=1 AND title='Low Fences'",
            [service.requests.library],
        )
        assert row
        track = Track(id="catalogRef", artist=row["artist"], title=row["title"], album=row["album"])
        mix = await service.repo.create(scene.owner, Definition(name="Dawn Café"))
        await store.execute("UPDATE playlist_mixes SET playlist_id='live' WHERE id=?", [mix])
        # After eleven refreshes this edition lives beyond the first page.
        for n in range(13):
            data = {
                "published_at": START + n + 1,
                "selected": [
                    track.model_dump()
                    | {"title": ("Draft" if n == 12 else "Encore") if n else track.title}
                ],
                "native_ids": [row["song_id"]],
            }
            await store.execute(
                "INSERT INTO playlist_runs(id,mix,created,state,data) VALUES(?,?,?,?,?)",
                [
                    f"edition{n}",
                    mix,
                    START - 100 + n,
                    "preview" if n == 12 else "published",
                    json.dumps(data),
                ],
            )
        await store.execute(
            "INSERT INTO taste_plays(owner_id,played_at,song_id,via) VALUES(?,?,?,'scrobble')",
            [scene.owner, START, row["song_id"]],
        )
        await store.execute(
            "INSERT INTO playlist_listens VALUES(?,?,?,?,?)",
            [scene.owner, START + 23 * 3600, "Café", "Next midnight", "March"],
        )
        return mix

    mix = scene.call(seed)
    path = f"home/history?{DAY}"
    page = mine.get(path + "&q=fences")
    assert page.status_code == 200 and "media-src 'self'" in page.headers["content-security-policy"]
    assert page.text.count("<strong>Low Fences</strong>") == 2
    assert "Played · " in page.text and "Dawn Café" in page.text
    assert "Low Fences" not in other.get(path).text and "Dawn Café" not in other.get(path).text
    result = mine.get(path + "&q=CAFE+fences&source=mixes").text
    assert "Played · " not in result and "Dawn Café" in result
    assert "Draft" not in mine.get(path + "&source=mixes").text
    url = f"/shijhon/playlists/{mix}/editions?show=edition0#songs"
    assert url in result
    assert '<section class="group" id="songs"' in mine.get(url).text
    assert "Low Fences" in mine.get(url).text
    (link,) = links(result)
    assert mine.get(link + "/preview", headers={"Range": "bytes=0-1"}).status_code == 206
    assert other.get(link).status_code == 404
    plays = mine.get(path + "&source=plays").text
    assert "Dawn Café" not in plays and "Low Fences" in plays and "Next midnight" not in plays
    imported = mine.get("home/history?q=next+midnight").text
    assert "Imported play" in imported and "Search catalog" in imported and not links(imported)
    assert "valid date" in mine.get("home/history?since=2025-02-29").text
    assert "valid date" in mine.get("home/history?since=2026-10-10&through=2026-10-01").text


def test_history_pages_count_matching_songs_and_keep_filters(scene: Scene, listeners):
    mine, _ = listeners
    store = scene.world.services.store

    async def seed():
        async with store.transaction() as db:
            await db.executemany(
                "INSERT INTO playlist_listens VALUES(?,?,?,?,?)",
                [(scene.owner, START + i, "Blues", f"Wave {i}", "Sea") for i in range(42)],
            )

    scene.call(seed)
    page = mine.get(f"home/history?{DAY}&q=blues&source=plays").text
    assert page.count("Imported play") == 40 and "Wave 41" in page
    next_page = html.unescape(re.search(r'href="([^"]+)">Older songs', page)[1])
    assert "q=blues" in next_page and "source=plays" in next_page and "start_zone=-60" in next_page
    older = mine.get("home/history" + next_page).text
    assert older.count("Imported play") == 2 and "Wave 0" in older
    assert "Newer songs" in older and "Older songs" not in older

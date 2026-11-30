"""What the final review reproduced, each in its smallest form: an artist picture checked
again once a pause lets it go, its upload's intent kept across an abrupt stop, and a pause
whose grant cannot be sent in time. (The observer between the two pins:
``test_backup_sets.py``; the cover sweep: ``tests/acceptance/test_backup_restore.py``.)"""

from __future__ import annotations

import contextlib
import shutil
import tempfile
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anyio
import pytest

from shijhon.artist_pictures import ArtistPictures
from shijhon.backups import control
from shijhon.catalog.model import CatalogArtist, CatalogRef
from shijhon.locks import Pause
from shijhon.store import Store

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


class Navidrome:
    """Navidrome's artist answers and image upload, as the pictures ask them."""

    def __init__(self) -> None:
        self.artist_now: dict[str, Any] = {"id": "ar1", "name": "Invented", "imageAbsent": True}
        self.uploads = 0
        self.after_upload: BaseException | None = None

    async def artist(self, ident: str) -> dict[str, Any]:
        return dict(self.artist_now)

    async def set_artist_image(self, ident: str, image: bytes, content_type: str) -> None:
        self.uploads += 1
        self.artist_now = {
            **self.artist_now,
            "uploadedImage": "ar1.png",
            "updatedAt": datetime.now(UTC).isoformat(),
        }
        if self.after_upload is not None:
            raise self.after_upload


class Catalog:
    async def artwork(self, url: str) -> tuple[bytes, str]:
        return PNG, "image/png"


async def pictures(store: Store, navidrome: Navidrome, pause: Pause) -> ArtistPictures:
    made = ArtistPictures(navidrome, Catalog(), store)  # type: ignore[arg-type]
    made.fence = pause

    async def found(ident: str, name: str) -> CatalogArtist:
        return CatalogArtist(CatalogRef("test", "a"), "Invented", "https://x.invalid/{w}x{h}")

    made.catalog_artist = found  # type: ignore[method-assign]
    return made


@pytest.mark.anyio
async def test_a_picture_set_by_a_person_while_the_upload_waited_is_kept(tmp_path: Path) -> None:
    store = await Store.open(tmp_path / "shijhon.sqlite3")
    try:
        navidrome, pause = Navidrome(), Pause()
        worker = await pictures(store, navidrome, pause)
        artist = dict(navidrome.artist_now)
        given: list[bool] = []
        async with anyio.create_task_group() as group, pause.paused(wait=1):

            async def give() -> None:
                given.append(await worker._give(artist))

            group.start_soon(give)
            await anyio.sleep(0.1)
            # A person sets a picture while the upload waits for the pause.
            navidrome.artist_now = {**navidrome.artist_now, "uploadedImage": "own.jpg",
                                    "imageAbsent": False}  # fmt: skip
        assert given == [False] and navidrome.uploads == 0
        assert await store.fetchone("SELECT * FROM artist_pictures") is None
    finally:
        await store.close()


@pytest.mark.anyio
async def test_an_upload_stopped_abruptly_is_taken_as_shijhon_s_by_the_next_pass(
    tmp_path: Path,
) -> None:
    store = await Store.open(tmp_path / "shijhon.sqlite3")
    try:
        navidrome = Navidrome()
        navidrome.after_upload = SystemExit(9)  # (the process ends right after the upload)
        worker = await pictures(store, navidrome, Pause())
        with pytest.raises(SystemExit):
            await worker._give(dict(navidrome.artist_now))
        record = await store.fetchone("SELECT * FROM artist_pictures WHERE artist_id = 'ar1'")
        assert record is not None and str(record["uploaded_at"]).startswith("uncertain ")
        # The next start's pass settles it: Navidrome changed the artist right then.
        again = await pictures(store, navidrome, Pause())
        await again._settle(navidrome.artist_now, record)
        settled = await store.fetchone("SELECT * FROM artist_pictures WHERE artist_id = 'ar1'")
        assert settled is not None and settled["state"] == "set"
    finally:
        await store.close()


@contextlib.contextmanager
def served(pause: Pause) -> Iterator[Path]:
    state = Path(tempfile.mkdtemp(prefix="shf-", dir="/tmp"))
    stop = threading.Event()

    def run() -> None:
        async def main() -> None:
            async with anyio.create_task_group() as group:
                group.start_soon(control.Control(state, pause).run)
                while not stop.is_set():  # noqa: ASYNC110 - a thread's event, not anyio's
                    await anyio.sleep(0.02)
                group.cancel_scope.cancel()

        anyio.run(main)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    for _ in range(500):
        if (state / control.SOCKET).exists():
            break
        anyio.run(anyio.sleep, 0.01)
    try:
        yield state
    finally:
        stop.set()
        thread.join(5)
        shutil.rmtree(state, ignore_errors=True)


def test_a_grant_that_cannot_be_sent_in_time_holds_writes_no_longer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(control, "MAX_SECONDS", 0.1)
    real = control._send

    async def slow(stream: Any, data: dict[str, Any]) -> None:
        if "pause" in data and data.get("ok") and "held" not in data:
            await anyio.sleep(0.5)  # (the grant takes longer than the deadline)
        await real(stream, data)

    monkeypatch.setattr(control, "_send", slow)
    pause = Pause()
    with served(pause) as state:
        sock = control.connect(state)
        with sock, pytest.raises(control.PauseFailed), control.paused(sock):
            pass
        assert not pause.active

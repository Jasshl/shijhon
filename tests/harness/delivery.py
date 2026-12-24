"""A running Shijhon in front of a test Navidrome, with fake add-ons as sources."""

from __future__ import annotations

import shutil
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anyio

from shijhon.app import Services, ShijhonApp
from shijhon.catalog.base import Catalog
from shijhon.catalog.model import CatalogRelease
from shijhon.collection.origins import Origins
from shijhon.config import load_settings
from shijhon.delivery import finalform, mpd, native
from shijhon.delivery.netpolicy import Reach
from shijhon.demo.archive import Service
from shijhon.placeholders.engine import MaterializeResult
from shijhon.store import Store
from shijhon.views.ids import CatalogId
from tests.harness.engine import PLACEHOLDER_FOLDER, catalog_release
from tests.harness.fake_addon import FakeAddon, FakeTrack, fake_resolver
from tests.harness.library import Format, frequency_for, tone
from tests.harness.navidrome import ADMIN_PASSWORD, ADMIN_USER, NavidromeInstance
from tests.harness.running import RunningServer
from tests.harness.subsonic import SubsonicClient

# Scaled-down timings (the 8-10 s byte-zero budget becomes 2.5 s in tests).
TEST_DELIVERY = {
    "budget_seconds": 2.5,
    "seek_timeout_seconds": 3.0,
    "cooldown_seconds": 1.5,
    "request_timeout_seconds": 5.0,
    "download_timeout_seconds": 30.0,
    # Tests play songs one after another: fetches ahead have tests of their own.
    "ahead_window_seconds": 0.0,
    # Owned test files are low-bitrate MP3s and M4As: they play as files, as before. The
    # minimum quality has tests of its own (test_K_quality.py).
    "quality_default": "any",
    # Test tones are a few seconds long, whatever the catalog says: the length check
    # has tests of its own.
    "length_tolerance_seconds": 0.0,
    "length_tolerance_percent": 0.0,
    # Tests ask their fake add-ons as fast as they run: the limits on what one add-on is
    # sent have tests of their own.
    "addon_requests_per_second": 0.0,
    "addon_audio_openings": 0,
    # ... and download the hour's allowance of songs in a row (its burst has tests too).
    "user_download_burst": 0,
}


@dataclass
class DeliveryWorld:
    nd: NavidromeInstance
    app: ShijhonApp
    server: RunningServer
    tmp: Path
    dns: dict[str, str]
    addons: list[FakeAddon] = field(default_factory=list)
    # Each placeholder's silent file's size as it was written (``final_form``).
    silent: dict[str, int | None] = field(default_factory=dict)

    @property
    def services(self) -> Services:
        assert self.app.services is not None
        return self.app.services

    def client(self, **kwargs: Any) -> SubsonicClient:
        return SubsonicClient(self.server.base_url, ADMIN_USER, ADMIN_PASSWORD, **kwargs)

    def wait_for_index(self) -> None:
        """Wait for startup to publish the library snapshot and clear its staged aliases."""

        async def indexed() -> None:
            refresh = self.services.collection_refresh
            assert refresh is not None and refresh.prepared is not None
            library = str(refresh.reader.library_id)
            with anyio.fail_after(60):
                while not await refresh.prepared(library) or refresh.running:
                    assert not refresh.problem, refresh.problem
                    await anyio.sleep(0.01)

        self.server.call(indexed, timeout=65)

    def addon(self, name: str, **kwargs: Any) -> FakeAddon:
        addon = FakeAddon(name, **kwargs)
        addon.start()
        self.addons.append(addon)
        return addon

    def add_source(
        self,
        addon: FakeAddon,
        *,
        reach: Reach = Reach.LOOPBACK,
        settings: dict[str, Any] | None = None,
        base_url: str | None = None,
        budget_seconds: float | None = None,
        step: int | None = None,
        step_seconds: float | None = None,
    ) -> int:
        """``step``: its step of the plan (default: a new last one); add-ons next to each
        other with one step start together. ``step_seconds``: its step's time;
        ``budget_seconds``: its time for a download."""
        return self.server.call(
            lambda: self.services.sources.add(
                addon.name,
                base_url or addon.base_url,
                settings,
                reach=reach,
                budget_seconds=budget_seconds,
                step=step,
                step_seconds=step_seconds,
            )
        )

    def clear_sources(self) -> None:
        async def clear() -> None:
            for row in await self.services.store.fetchall("SELECT id FROM sources"):
                await self.services.sources.remove(row["id"])

        self.server.call(clear)

    def materialize(self, release: CatalogRelease, **kwargs: Any) -> MaterializeResult:
        result: MaterializeResult = self.server.call(
            lambda: self.services.engine.materialize(release, **kwargs)
        )
        for song_id in result.created.values():
            self._silent_size(song_id)
        return result

    def _row(self, song_id: str) -> Any:
        """The song's placeholder row - or, for the old ID of a release taken out, the row
        its record keeps (a plain stream of it plays with that row's tags)."""

        async def find() -> Any:
            row = await self.services.store.fetchone(
                "SELECT tags, placeholder_path, state FROM placeholders WHERE song_id = ?",
                [song_id],
            )
            if row is not None:
                return row
            kept = await self.services.engine.removed_row(song_id)
            return None if kept is None else {**kept, "state": "removed"}

        return self.server.call(find)

    def _silent_size(self, song_id: str) -> int | None:
        """The placeholder's silent file's size, noted while it is there."""
        if song_id not in self.silent:
            row = self._row(song_id)
            path = self.nd.music / row["placeholder_path"] if row is not None else None
            silent = row is not None and row["state"] == "placeholder"
            self.silent[song_id] = path.stat().st_size if path and silent else None
        if self._row(song_id)["state"] == "removed":
            return None  # (its silent file is gone: no size to avoid)
        return self.silent[song_id]

    def final_form(self, song_id: str, audio: Path | bytes, *, tags: str | None = None) -> bytes:
        """What a client is sent of the placeholder ``song_id`` whose add-on has ``audio``:
        the song's final library file - the audio with the placeholder's tags (``tags``:
        those it had when its link first answered, when they changed since) written in
        (``delivery/finalform.py``). Audio that is not served so is sent as it is."""
        source = audio if isinstance(audio, bytes) else audio.read_bytes()
        row = self._row(song_id)
        recipe = finalform.Recipe(tags or row["tags"])
        try:
            plan = finalform.run(
                finalform.planning(len(source), recipe),
                lambda offset, size: source[offset : offset + size],
                self._silent_size(song_id),
            )
        except finalform.Unplanned:
            return source
        return finalform.whole(plan, source)

    def dash_form(
        self,
        song_id: str | None,
        folder: Path,
        quality: tuple[str, str] = ("any", "lossless"),
        *,
        tags: str | None = None,
    ) -> bytes:
        """``dash_native``'s file."""
        return self.dash_native(song_id, folder, quality, tags=tags)[0]

    def dash_native(
        self,
        song_id: str | None,
        folder: Path,
        quality: tuple[str, str] = ("any", "lossless"),
        *,
        tags: str | None = None,
    ) -> tuple[bytes, native.Native]:
        """What a client is sent of a DASH song served at once whose add-on's manifest is
        ``folder``'s (the representation ``quality`` chooses): its audio as a native file
        (``delivery.native``) with the placeholder ``song_id``'s tags (``tags``: those it
        had when its link first answered; ``song_id`` None: no tags)."""
        plan = mpd.plan((folder / "out.mpd").read_bytes(), "http://x.invalid/d/out.mpd", quality)

        def read(part: mpd.Part) -> bytes:
            data = (folder / part.url.rsplit("/", 1)[1]).read_bytes()
            return data if part.first is None else data[part.first : (part.last or 0) + 1]

        assert plan.init is not None
        info = native.read_init(read(plan.init), plan.kind)
        segments = [read(part) for part in plan.media]
        scans = []
        for number, segment in enumerate(segments):
            first = 4 if plan.kind == "mp3" and number == 0 else 0
            scan = native.Scan(info, prefix=len(segment), first=first)
            scan.feed(0, segment, len(segment))
            scans.append(scan.result())
        recipe = None
        not_size = None
        if song_id is not None:
            recipe = finalform.Recipe(tags or self._row(song_id)["tags"])
            not_size = self._silent_size(song_id)
        made = native.assemble(info, scans, recipe, not_size=not_size)
        data = made.head + b"".join(made.payload(n, s) for n, s in enumerate(segments))
        return data, made

    def coming_form(self, catalog_song: str, audio: Path | bytes) -> bytes:
        """What a play of a catalog song (its catalog ID) that begins before its commit is
        sent: the audio in the form its placeholder's file will have - with the tags the
        commit will write (``PlaceholderEngine.coming_tags``)."""
        source = audio if isinstance(audio, bytes) else audio.read_bytes()
        cid = CatalogId.parse(catalog_song)
        assert cid is not None and cid.kind == "tr"
        services = self.services

        async def tags() -> str | None:
            catalog = services.catalog
            assert catalog is not None
            track = await catalog.song(cid.ref.id)
            assert track.album is not None
            release = await catalog.album(track.album.id)
            return await services.engine.coming_tags(release, cid.ref)

        found = self.server.call(tags)
        assert found is not None
        try:
            plan = finalform.run(
                finalform.planning(len(source), finalform.Recipe(found)),
                lambda offset, size: source[offset : offset + size],
            )
        except finalform.Unplanned:
            return source
        return finalform.whole(plan, source)

    def catalog_play(self, answer: Any, catalog_song: str, audio: Path | bytes) -> bytes:
        """What a play of a catalog song before its commit was to be sent, by its answer: its
        final form when the answer says it is in it (Shijhon's own ETag), else the add-on's
        file - a play whose tags were not to be had (no album named, not in time)."""
        source = audio if isinstance(audio, bytes) else audio.read_bytes()
        if str(answer.headers.get("etag", "")).startswith('"sf-'):
            return self.coming_form(catalog_song, source)
        return source

    def audio(self, seed: str, fmt: Format = "flac", seconds: float = 3) -> Path:
        path = self.tmp / f"{seed}-{uuid.uuid4().hex[:6]}.{fmt}"
        shutil.copyfile(tone(frequency_for(seed), seconds, fmt), path)
        return path

    def placeholder_track(
        self,
        key: str,
        addons: list[FakeAddon],
        *,
        fmt: Format = "flac",
        seconds: float = 3,
        **track: Any,
    ) -> tuple[str, dict[FakeAddon, FakeTrack], Path]:
        """Materialize a one-track catalog release and give each add-on its audio.
        Returns (song ID, fake tracks, the audio file)."""
        release = catalog_release(key, f"Title {key}", f"Artist {key}", 1, seconds=int(seconds))
        result = self.materialize(release)
        song_id = result.created[release.tracks[0].ref]
        audio = self.audio(key, fmt, seconds)
        isrc = release.tracks[0].isrc
        assert isrc is not None
        fakes = {a: a.add(FakeTrack(isrc=isrc, audio=audio, **track)) for a in addons}
        return song_id, fakes, audio

    def placeholder_files(self) -> list[Path]:
        """Files in the placeholder folder (not the hidden staging area)."""
        folder = self.nd.music / PLACEHOLDER_FOLDER
        if not folder.exists():
            return []
        return sorted(
            p
            for p in folder.rglob("*")
            if p.is_file() and not any(part.startswith(".") for part in p.relative_to(folder).parts)
        )

    def placeholder_rows(self) -> int:
        async def count() -> int:
            row = await self.services.store.fetchone("SELECT COUNT(*) AS n FROM placeholders")
            return int(row["n"]) if row else 0

        return self.server.call(count)

    def stop(self) -> None:
        self.server.stop()
        RunningServer.stop_all(
            server for addon in self.addons for server in (addon.main, addon.cdn)
        )


@contextmanager
def delivery_world(
    nd: NavidromeInstance,
    tmp: Path,
    *,
    real_dns: bool = False,
    catalog: Catalog | None = None,
    fill: bool | dict[str, Any] = False,
    covers: dict[str, Any] | None = None,
    catalog_settings: dict[str, Any] | None = None,
    navidrome_database: Path | None = None,
    usage_export: Path | None = None,
    cleanup: dict[str, Any] | None = None,
    agents: bool = False,
    real_audio_accounts: Sequence[str] = (),
    audiomuse: dict[str, Any] | None = None,
    music_imports: dict[str, Any] | None = None,
    server: dict[str, Any] | None = None,
    public_url: str = "",
    demo_archive: str | None = None,
    **delivery: Any,
) -> Iterator[DeliveryWorld]:
    """``fill``: match and fill partially owned albums (off by default: its background
    catalog requests would disturb suites that count them); a dict gives its settings.
    ``covers``: catalog cover settings (covers fetched ahead are off by default, for the
    same reason). ``catalog_settings``: the rest of the ``[catalog]`` section (its kind
    and the adapter's settings; the catalog itself is the one given).
    ``usage_export`` (the usage export) or ``navidrome_database`` (Navidrome's database
    itself, read only), and ``cleanup``: the cleanup of unused releases (none without one
    of the two). ``real_audio_accounts``: ``[placeholders] real_audio_accounts``.
    ``audiomuse``: the ``[audiomuse]`` settings, so that the app connects to a sound
    analyzer (a fake one) as it does in an installation. ``music_imports``: the
    ``[music_imports]`` settings; enabled, the library's personal import policy is set up
    first, as a new installation's is. ``server``: the
    ``[server]`` settings (a path prefix); ``public_url``: with ``agents``, the agent
    address (a reverse proxy's in front of this Shijhon) instead of Shijhon's own.
    ``demo_archive``: the address of a stand-in Internet Archive on this machine
    (``tests.harness.fake_archive``) for the demo catalog."""
    dns = {"private.fake.test": "10.20.30.40", "metadata.fake.test": "169.254.169.254"}
    settings = load_settings(
        None,
        state_dir=tmp / "state",
        navidrome={
            "url": nd.base_url,
            "user": ADMIN_USER,
            "password": ADMIN_PASSWORD,
            "library_path": nd.music,
            "database_path": navidrome_database,
            "usage_export_path": usage_export,
        },
        placeholders={
            "folder": PLACEHOLDER_FOLDER,
            "real_audio_accounts": list(real_audio_accounts),
        },
        cleanup=cleanup or {},
        delivery={**TEST_DELIVERY, **delivery},
        fill=fill if isinstance(fill, dict) else {"enabled": fill},
        catalog={"prefetch_covers": 0, **(covers or {}), **(catalog_settings or {})},
        audiomuse=audiomuse or {},
        music_imports=music_imports or {},
        server=server or {},
    )
    if settings.music_imports.enabled:

        async def personal() -> None:
            store = await Store.open(settings.database_path)
            try:
                await Origins(store).initialize_personal(str(settings.navidrome.library_id))
            finally:
                await store.close()

        anyio.run(personal)
    resolver = {} if real_dns else {"resolver": fake_resolver(dns)}
    app = ShijhonApp(settings, catalog=catalog, **resolver)
    if demo_archive is not None:
        app.demo.service = Service(api=demo_archive)
        app.demo.reach = Reach.LOOPBACK
    running = RunningServer(app)
    if agents:
        settings.agents.public_url = public_url or running.base_url
    running.start()
    if agents:
        assert app.agents
        app.agents.login_attempts.limit = 1000
    world = DeliveryWorld(nd, app, running, tmp, dns)
    try:
        yield world
    finally:
        world.stop()

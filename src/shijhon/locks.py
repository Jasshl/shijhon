"""Per-key locks that disappear when nobody holds or waits for them."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext

import anyio


class KeyedLocks:
    def __init__(self) -> None:
        self._locks: dict[str, tuple[anyio.Lock, int]] = {}

    @asynccontextmanager
    async def hold(self, key: str) -> AsyncIterator[None]:
        lock, users = self._locks.get(key, (anyio.Lock(), 0))
        self._locks[key] = (lock, users + 1)
        try:
            async with lock:
                yield
        finally:
            lock, users = self._locks[key]
            if users <= 1:
                del self._locks[key]
            else:
                self._locks[key] = (lock, users - 1)

    @asynccontextmanager
    async def hold_now(self, key: str) -> AsyncIterator[bool]:
        """``key`` held at once (True) - or not at all (False) while someone holds or waits
        for it: nothing waits here."""
        if key in self._locks:
            yield False
            return
        lock = anyio.Lock()
        lock.acquire_nowait()
        self._locks[key] = (lock, 1)
        try:
            yield True
        finally:
            lock.release()
            lock, users = self._locks[key]
            if users <= 1:
                del self._locks[key]
            else:
                self._locks[key] = (lock, users - 1)

    def held(self, key: str) -> bool:
        """Whether someone holds (or waits for) ``key``."""
        return key in self._locks

    def __len__(self) -> int:
        return len(self._locks)


class Pause:
    """Work that can be paused for a moment: a backup pauses the library's writes while it
    notes what the stores hold, so that its copies are of one state.

    ``working`` wraps each piece of work. ``paused`` waits until none is under way - new
    work starts meanwhile as ever: a pause never makes work queue behind a long piece of
    it - and then holds new work back until it ends. Work under way is never interrupted,
    and work held back goes on as soon as the pause ends."""

    def __init__(self) -> None:
        self._working = 0
        self._paused = False
        self._resumed = anyio.Event()
        self._quiet = anyio.Event()

    @property
    def active(self) -> bool:
        """Whether a pause is on."""
        return self._paused

    @asynccontextmanager
    async def working(self) -> AsyncIterator[None]:
        while self._paused:
            await self._resumed.wait()
        self._working += 1  # (no checkpoint since the pause was seen to be off)
        try:
            yield
        finally:
            self._working -= 1
            if not self._working:
                self._quiet.set()

    @asynccontextmanager
    async def paused(self, *, wait: float) -> AsyncIterator[bool]:
        """Hold new work back once none is under way; yields whether that came within
        ``wait`` seconds (False: nothing is held back, and nothing may be assumed). One
        pause at a time: a second one waits for the first to end."""
        got = False
        with anyio.move_on_after(wait):
            while self._working or self._paused:
                if self._paused:
                    await self._resumed.wait()
                    continue
                self._quiet = anyio.Event()
                await self._quiet.wait()
            self._paused = got = True  # (no checkpoint since both were seen to be off)
            self._resumed = anyio.Event()
        try:
            yield got
        finally:
            if got:
                self._paused = False
                self._resumed.set()


def fenced(pause: Pause | None) -> AbstractAsyncContextManager[None]:
    """``pause.working()``, or nothing where there is no pause (tests of one part alone)."""
    return pause.working() if pause is not None else nullcontext()

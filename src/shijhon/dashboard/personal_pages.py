"""Each person's own settings: Appearance and Audio quality."""

from __future__ import annotations

import logging

from starlette.requests import Request
from starlette.responses import Response

from shijhon.dashboard.auth import Session
from shijhon.dashboard.core import DashboardCore, Flash, printable
from shijhon.dashboard.saved import ACCENTS, APPEARANCE, DEFAULT_ACCENT, REMOVE
from shijhon.delivery.quality_gate import CHOICES as QUALITY_CHOICES

log = logging.getLogger(__name__)


# A person's lowest audio quality (the Audio quality page), as the choices read.
# A number is for compressed audio alone: lossless audio is accepted at any bitrate, except
# with "Lossless only"; every choice but "Any" also asks for 44.1 kHz.
QUALITY_LABELS = {
    "any": "Any",
    "128": "128 kb/s",
    "160": "160 kb/s",
    "192": "192 kb/s",
    "256": "256 kb/s",
    "320": "320 kb/s",
    "lossless": "Lossless only",
}


# What a choice asks for, both kinds of audio apart.
QUALITY_WORDS = {
    "any": "Any quality.",
    "lossless": "Lossless audio only (FLAC, ALAC…), at 44.1 kHz or more.",
    **{
        kbps: f"Compressed audio (MP3, AAC, Opus…): at least {kbps} kb/s."
        " Lossless audio (FLAC, ALAC…) at any bitrate. Both at 44.1 kHz or more."
        for kbps in ("128", "160", "192", "256", "320")
    },
}


ACCENT_NAMES = {
    "green": "Deep green",
    "teal": "Teal",
    "slate": "Slate blue",
    "graphite": "Graphite",
    "purple": "Purple",
}


class PersonalPages(DashboardCore):
    async def appearance_page(self, request: Request, session: Session) -> Response:
        assert self.saved is not None
        saved_now = False
        if request.method == "POST":
            accent = request.state.form.get("accent", "")
            if accent in ACCENTS:
                await self.saved.put(
                    f"{APPEARANCE}:{session.user_id}",
                    {"accent": REMOVE if accent == DEFAULT_ACCENT else accent},
                    session.user_id,
                )
                log.info("dashboard: %s chose the accent %s", printable(session.username), accent)
                self._remember(session, Flash("appearance", words="Accent color saved."))
            return self._see("/appearance")
        flash = self._flash_for(session, "appearance")
        saved_now = flash is not None
        return await self._render(
            "appearance.html",
            session=session,
            current="appearance",
            accents=[(key, ACCENT_NAMES[key]) for key in ACCENTS],
            chosen=await self.saved.accent(session.user_id),
            saved_now=saved_now,
        )

    async def quality_page(self, request: Request, session: Session) -> Response:
        """Each person's lowest audio quality (``delivery/quality_gate.py``)."""
        services = self.services
        minimums = services.quality if services is not None else None
        if request.method == "POST":
            if minimums is not None:
                form = request.state.form
                if form.get("reset"):
                    await minimums.set(session.user_id, None, by=session.user_id)
                    words = "You use the server's default again."
                elif (choice := form.get("minimum", "")) in QUALITY_CHOICES:
                    await minimums.set(session.user_id, choice, by=session.user_id)
                    await minimums.set_upgrades(
                        session.user_id, form.get("upgrade") == "on", by=session.user_id
                    )
                    words = "Lowest quality saved."
                else:
                    words = ""
                if words:
                    log.info(
                        "dashboard: %s chose the lowest quality %s",
                        printable(session.username),
                        "default" if form.get("reset") else form.get("minimum", ""),
                    )
                    self._remember(session, Flash("quality", words=words))
            return self._see("/quality")
        flash = self._flash_for(session, "quality")
        own = await minimums.choice(session.user_id) if minimums is not None else None
        upgrades = await minimums.upgrades(session.user_id) if minimums is not None else True
        default = minimums.default if minimums is not None else "any"
        return await self._render(
            "quality.html",
            session=session,
            current="quality",
            available=minimums is not None,
            choices=[(value, QUALITY_LABELS[value]) for value in QUALITY_CHOICES],
            chosen=own or default,
            own=own is not None,
            default_words=QUALITY_WORDS.get(default, ""),
            upgrades=upgrades,
            words=QUALITY_WORDS,
            saved_now=flash.words if flash is not None else "",
        )

"""The real format of a play from the add-ons in ``getNowPlaying``.

Listings describe a catalog song, and a placeholder's silent file, as FLAC with a bitrate of
0: a song's description stays the same from answer to answer, and its next play may come
from another add-on in another format. While a listener's play of a placeholder (also a
catalog song that its "now playing" report put in the library) comes from the add-ons, its
``getNowPlaying`` entry carries what that play is: the ``suffix`` Navidrome would give a
file of it, the ``contentType`` its audio was sent as and its ``bitRate`` - as Shijhon
learned them when the play's first audio reached the client (``Interceptor.now_playing``).
An entry is matched to a play by its account (``username``, exactly as Navidrome names it),
its player (``playerName``: the client name Navidrome registered it by) and its song; two
entries alike in all three (two devices with one client name) keep Navidrome's values. An
app may stream under one client name and report what it plays under another (NaviBeat:
"NaviBeat" and "NaviBeat Mac"), and Navidrome names the entry after the report: such an
entry shows the one play its report was linked to - a report of the song by that client
name of the same account, from the same address, within a minute of the play's start,
when the play's own client never reported it (``Interceptor.note_report``). Once
that play ends - the listener began the song anew in any form, or its audio went into the
library - the entry is Navidrome's again. Nothing is asked of any add-on, and nothing
waits.

Every other entry stays as Navidrome gives it: owned songs, also one played from the
add-ons because its file is below the listener's minimum quality, songs whose audio is in
the library, and a placeholder that plays an owned recording. JSON and XML are both
answered so; JSONP and HEAD get Navidrome's own answer.
"""

from __future__ import annotations

import logging
from typing import Any

from shijhon.delivery.intercept import Interceptor
from shijhon.proxy.app import Handler, HandlerResult, RequestContext
from shijhon.proxy.params import RestCall
from shijhon.proxy.upstream import Upstream
from shijhon.store import Store
from shijhon.views.answers import accepts_gzip, raw_library_answer

log = logging.getLogger(__name__)


class NowPlaying:
    def __init__(self, store: Store, upstream: Upstream, interceptor: Interceptor) -> None:
        self.store = store
        self.upstream = upstream
        self.interceptor = interceptor

    def wrap(self, inner: Handler | None) -> Handler:
        async def handle(call: RestCall, ctx: RequestContext) -> HandlerResult:
            try:
                result = await self._answer(call, ctx)
            except Exception as exc:  # Navidrome's own answer, as before
                log.warning("now playing failed: %s", type(exc).__name__)
                result = None
            if result is not None:
                return result
            return await inner(call, ctx) if inner is not None else None

        return handle

    async def _answer(self, call: RestCall, ctx: RequestContext) -> HandlerResult:
        if call.fmt == "jsonp" or ctx.head or not self.interceptor.hearing():
            return None  # (no play from the add-ons is known: Navidrome's answer, untouched)
        answer = await raw_library_answer(self.upstream, call)  # (Navidrome checks the caller)
        if answer is None:
            return None
        compress = accepts_gzip(call)
        found = await answer.parsed("nowPlaying")
        if found is None:
            return answer.reply(compress=compress)  # (a refusal, an error: as it is)
        document, playing = found
        entries = playing.get("entry")
        if isinstance(entries, dict):
            entries = [entries]
        if not isinstance(entries, list):
            return answer.reply(compress=compress)
        listed = [
            e
            for e in entries
            if isinstance(e, dict) and e.get("id") and e.get("username") and e.get("playerName")
        ]
        seen: dict[tuple[str, str, str], int] = {}
        for entry in listed:
            alike = (str(entry["username"]), str(entry["playerName"]), str(entry["id"]))
            seen[alike] = seen.get(alike, 0) + 1
        keys = await self._placeholders(sorted({str(e["id"]) for e in listed}))
        changed = False
        for entry in listed:
            user, player, song = str(entry["username"]), str(entry["playerName"]), str(entry["id"])
            key = keys.get(song)
            if key is None or seen[(user, player, song)] > 1:
                continue  # (not a placeholder, or not one play to tell: Navidrome's entry)
            real = self.interceptor.now_playing(user, player, key, _seconds(entry.get("duration")))
            if real is None:
                continue
            entry["suffix"], entry["contentType"], entry["bitRate"] = real
            changed = True
        return answer.reply(document=document if changed else None, compress=compress)

    async def _placeholders(self, song_ids: list[str]) -> dict[str, str]:
        """The songs among ``song_ids`` that are placeholders (silent still), each with the
        key its plays are known by (its catalog track). One whose audio is in the library
        now is no longer shown so: what its plays sent is forgotten."""
        if not song_ids:
            return {}
        marks = ",".join("?" * len(song_ids))
        rows = await self.store.fetchall(
            "SELECT song_id, track_ref, state FROM placeholders"  # noqa: S608
            f" WHERE song_id IN ({marks})",
            song_ids,
        )
        found: dict[str, str] = {}
        for row in rows:
            key = str(row["track_ref"] or row["song_id"])
            if row["state"] == "placeholder":
                found[str(row["song_id"])] = key
            else:
                self.interceptor.retire_heard(key)
        return found


def _seconds(value: Any) -> float:
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return 0.0

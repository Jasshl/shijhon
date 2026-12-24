"""Taste reads and reversible steering for the current agent grant."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any, Literal

from mcp.server import MCPServer
from mcp.types import CallToolResult, ToolAnnotations
from pydantic import Field, field_validator

from shijhon.matching.normalize import fold
from shijhon.playlists.model import Model, Suggestion, is_text
from shijhon.playlists.requests import RequestError, SetupRequired, digest
from shijhon.taste import Taste
from shijhon.taste.genres import genres
from shijhon.taste.steering import SteeringError
from shijhon.taste.tuning import AGENT_BATCH_SIZE

if TYPE_CHECKING:
    from shijhon.agents.tools import Tools

SECTIONS = ("artists", "lately", "genres", "steering", "follows", "settings", "hidden")
SOURCES = ("library", "forgotten", "deeper", "similar", "together", "sound", "love")
FOLLOW = ("always_follow", "stop_following", "automatic")


class Change(Model):
    """Use an item_id when two songs or albums have the same name."""

    action: Literal[
        "hide", "unhide", "boost", "less", "clear", "always_follow", "stop_following", "automatic"
    ]
    kind: Literal["song", "artist", "album", "genre"]
    item_id: str = Field(default="", max_length=300)
    name: str = Field(default="", max_length=300)
    note: str = Field(default="", max_length=300)

    @field_validator("item_id", "name", "note")
    @classmethod
    def printable(cls, text: str) -> str:
        if not is_text(text):
            raise ValueError("Use plain text.")
        return text.strip()


def _page(limit: int, offset: int) -> None:
    if not 1 <= limit <= 100 or offset < 0 or offset > 2**31 - 1:
        raise RequestError("Use a nonnegative offset and a limit of 1 to 100.")


def _visible_action(action: str) -> str:
    return "less" if action == "turn_off" else action


def visible_reason(text: str, ratings: bool) -> str:
    """Keep general taste explanations without spelling out rating evidence."""
    if ratings:
        return text
    return re.sub(r"(?:; )?rated (?:highly|low)(?:; )?", "; ", text).strip("; ")


async def _target(taste: Taste, owner: str, change: Change) -> dict[str, str]:
    """Resolve plain names locally. Never guess which of two recordings the user meant."""
    item, name = change.item_id, change.name
    if not item and not name:
        raise RequestError("Give each choice an item_id or name.")
    if change.kind == "genre":
        item = fold(name or item)
    elif not item or change.kind == "artist":
        # The column names are constants and the values stay bound parameters.
        ident, title = {
            "artist": ("artist_id", "artist"),
            "album": ("album_id", "album"),
            "song": ("song_id", "title"),
        }[change.kind]
        column = ident if item else title
        rows = await taste.store.fetchall(
            f"SELECT DISTINCT {ident}, {title} FROM collection_tracks"  # noqa: S608
            f" WHERE library_id=? AND present=1 AND {column}=? COLLATE NOCASE LIMIT 2",
            [taste.profiles.library_id, item or name],
        )
        choices = {str(r[0]): str(r[1]) for r in rows}
        if change.kind == "artist":
            artists = await taste.store.fetchall(
                "SELECT DISTINCT artist_id, name FROM ("
                " SELECT artist_id, name FROM taste_artists WHERE owner_id=? UNION ALL"
                " SELECT artist_id, name FROM new_release_follows WHERE owner_id=? UNION ALL"
                " SELECT artist_id, name FROM new_release_artists WHERE owner_id=?)"
                " WHERE (?<>'' AND artist_id=?) OR (?='' AND name=? COLLATE NOCASE) LIMIT 2",
                [owner, owner, owner, item, item, item, name],
            )
            choices.update({str(r[0]): str(r[1]) for r in artists})
        if len(choices) > 1:
            raise RequestError("Several items have that name. Send the exact item_id.")
        if choices:
            if item and name and fold(name) != fold(next(iter(choices.values()))):
                raise RequestError("The artist name does not match that item_id.")
            item, name = next(iter(choices.items()))
        elif (
            not item
            and change.kind == "artist"
            and name
            and change.action not in FOLLOW
            and fold(name)
        ):
            item = "name:" + fold(name)
        elif not item or (change.action in FOLLOW and not name):
            raise RequestError("No matching item. Send its item_id and name.")
    return {
        "action": change.action,
        "kind": change.kind,
        "item_id": item,
        "name": name or item,
        "note": change.note,
    }


async def _basis(taste: Taste, owner: str, read_ratings: bool, stopped: bool) -> dict[str, Any]:
    row = await taste.store.fetchone(
        "SELECT SUM(play_count), SUM(hand_favorites), SUM(bulk_favorites)"
        " FROM taste_artists WHERE owner_id=?",
        [owner],
    )
    assert row is not None
    plays = 0 if stopped else int(row[0] or 0)
    hand = int(row[1] or 0)
    favorites = hand + int(row[2] or 0)
    days = 0 if stopped else round(await taste.profiles.log_days(owner), 1)
    evidence = plays + favorites
    basis = {
        "plays": plays,
        "days": days,
        "favorites": favorites,
        "hand_favorites": hand,
        "confidence": "good"
        if evidence >= 100 and days >= 14
        else "fair"
        if evidence >= 15
        else "thin",
    }
    if read_ratings:
        rated = await taste.store.fetchone(
            "SELECT count(*) FROM taste_ratings WHERE owner_id=? AND rating>0", [owner]
        )
        assert rated is not None
        basis["ratings"] = int(rated[0])
    return basis


class TasteTools:
    def __init__(self, tools: Tools) -> None:
        self.tools = tools
        self.service = tools.service

    @property
    def taste(self) -> Taste:
        if not self.service.taste:
            raise SetupRequired("taste", "Discovery is starting. Try again shortly.")
        return self.service.taste

    async def profile(self, sections: list[str] | None, limit: int, offset: int) -> dict[str, Any]:
        wanted = set(SECTIONS if sections is None else sections)
        if not wanted or not wanted <= {*SECTIONS, "ratings"}:
            raise RequestError("Choose one or more named taste sections.")
        token = await self.tools.auth(
            "history", *(("ratings",) if "ratings" in wanted else ()), discovery=True
        )
        _page(limit, offset)
        owner = str(token.subject)
        ratings = "ratings" in token.scopes
        taste = self.taste
        settings = await taste.steering.settings(owner)
        data: dict[str, Any] = {
            "basis": await _basis(taste, owner, ratings, settings.stop_learning),
            "offset": offset,
            "limit": limit,
        }
        page = slice(offset, offset + limit)
        if "settings" in wanted:
            data["settings"] = {
                "rating_steering": settings.rating_steering,
                "earlier_ratings": settings.earlier_ratings,
                "stop_learning": settings.stop_learning,
                "new_music": settings.new_music,
                "done_percent": {
                    "agent": settings.agent_percent,
                    "described": settings.prompt_percent,
                    "discovery": settings.mix_percent,
                },
            }
        if "artists" in wanted or "follows" in wanted:
            changes = await taste.store.fetchall(
                "SELECT artist_id, name, mode FROM new_release_follows WHERE owner_id=?", [owner]
            )
            modes = {str(row[0]): str(row[2]) for row in changes}
            releases = self.tools.releases
            followed = await releases.artists(owner) if releases else []
            names = {a.artist_id: a.name for a in followed}
            names.update({str(row[0]): str(row[1]) for row in changes})
            if "follows" in wanted:
                data["follows"] = [
                    {"artist_id": key, "name": names[key], "mode": modes.get(key, "auto")}
                    for key in list(names)[page]
                ]
            if "artists" in wanted:
                levels = (await taste.steering.levels(owner)).artists
                artists = await taste.profiles.steered(owner, limit=offset + limit)
                data["artists"] = [
                    {
                        "artist_id": a.artist_id,
                        "name": a.name,
                        "level": "top" if affinity >= 5 else "strong" if affinity >= 2 else "some",
                        "affinity": round(affinity, 4),
                        "momentum": round(a.momentum, 4),
                        "reason": visible_reason(a.reason, ratings),
                        "plays": a.play_count + a.guest_count,
                        "last_played": a.last_played,
                        "hand_favorites": a.hand_favorites,
                        "bulk_favorites": a.bulk_favorites,
                        "kept_albums": a.kept_albums,
                        "followed": a.artist_id in names and modes.get(a.artist_id) != "never",
                        "steering": "boost"
                        if levels.get(a.artist_id, 1) > 1
                        else "less"
                        if a.artist_id in levels
                        else "auto",
                    }
                    for a, affinity in artists[page]
                ]
        if "genres" in wanted:
            strengths = await genres(taste, owner, limit=offset + limit)
            data["genres"] = [{"name": name, "strength": value} for name, value in strengths[page]]
        if "lately" in wanted:
            rows = (
                await taste.store.fetchall(
                    "SELECT song_id, started_at, kind, listened FROM taste_skips WHERE owner_id=?"
                    " AND undone=0 ORDER BY started_at DESC LIMIT ? OFFSET ?",
                    [owner, limit, offset],
                )
                if not settings.stop_learning
                else []
            )
            data["lately"] = [dict(row) for row in rows]
        if "steering" in wanted:
            # Explicit hides and one-star ratings share a single hidden list.
            # Exposing the former separately would identify the latter by subtraction.
            rows = await taste.store.fetchall(
                "SELECT action, kind, item_id, name, source, created_at FROM taste_steering"
                " WHERE owner_id=? AND undone_at IS NULL"
                " AND (? OR action NOT IN ('hide','not_for_me')) ORDER BY created_at DESC, id DESC"
                " LIMIT ? OFFSET ?",
                [owner, ratings, limit, offset],
            )
            data["steering"] = [dict(r) | {"action": _visible_action(r["action"])} for r in rows]
        if "hidden" in wanted:
            hidden = await taste.steering.hidden(owner)
            items = [("song", hidden.songs), ("album", hidden.albums), ("artist", hidden.artists)]
            data["hidden"] = [
                {"kind": kind, "item_id": item} for kind, ids in items for item in sorted(ids)
            ][page]
        if "ratings" in wanted:
            rows = await taste.store.fetchall(
                "SELECT kind, item_id, rating FROM taste_ratings WHERE owner_id=? AND rating>0"
                " ORDER BY kind, item_id LIMIT ? OFFSET ?",
                [owner, limit, offset],
            )
            data["ratings"] = [dict(row) for row in rows]
        await self.tools.auth("history", *(("ratings",) if ratings else ()))
        return data

    async def suggest(
        self,
        count: int,
        dial: int,
        sources: list[str] | None,
        exclude: list[str] | None,
        seed_artists: list[str] | None,
        seed_songs: list[Suggestion] | None,
    ) -> dict[str, Any]:
        from shijhon.playlists.discovery import suggestions

        token = await self.tools.auth("history", discovery=True)
        _page(count, 0)
        if dial not in (20, 35, 50, 70, 85):
            raise RequestError("Use 20, 35, 50, 70 or 85 for the dial.")
        if sources is not None and (not sources or not set(sources) <= set(SOURCES)):
            raise RequestError("Choose one or more known sources.")
        if (
            len(exclude or []) > 100
            or len(seed_artists or []) + len(seed_songs or []) > 20
            or any(
                not s.strip() or not is_text(s) or len(s) > 1000
                for s in [*(exclude or []), *(seed_artists or [])]
            )
        ):
            raise RequestError("Use up to 20 seeds and 100 exclusions.")
        owner, grant = str(token.subject), self.tools.grant(token)
        connection = await self.service.connection(owner)
        songs = await suggestions(
            self.service,
            connection,
            count,
            dial=dial,
            sources=sources,
            seed_artists=seed_artists,
            seed_songs=seed_songs,
            exclude=exclude,
        )
        token = await self.tools.auth("history")
        return {
            "pool_age": 0,
            "songs": [
                {
                    "ref": self.service.requests.suggest(owner, grant, song),
                    "key": song.key,
                    "artist": song.artist,
                    "title": song.title,
                    "album": song.album,
                    "source": song.source,
                    "reason": visible_reason(song.reason, "ratings" in token.scopes),
                    "score": round(song.score, 4),
                    "new_artist": song.unfamiliar,
                    "new_song": bool(song.numbers["new_song"])
                    if "new_song" in song.numbers
                    else None,
                    "last_played": song.numbers.get("last_played"),
                    "resolved": bool(song.id),
                    **({"song_id": song.id} if song.id and "library" in token.scopes else {}),
                }
                for song in songs[:count]
            ],
        }

    async def feedback(self, request_id: str, offset: int, limit: int) -> dict[str, Any]:
        from shijhon.taste.feedback import playlist_feedback

        token = await self.tools.auth("status", discovery=True)
        _page(limit, offset)
        if not request_id or len(request_id) > 100:
            raise RequestError("Use a playlist request ID.")
        read_ratings = "ratings" in token.scopes
        result = await playlist_feedback(
            self.service,
            await self.service.connection(str(token.subject)),
            request_id,
            read_ratings=read_ratings,
            offset=offset,
            limit=limit,
        )
        await self.tools.auth("status", *(("ratings",) if read_ratings else ()))
        return result

    async def steer(
        self,
        changes: list[Change] | None,
        rating_steering: bool | None,
        dry_run: bool,
        key: str,
    ) -> dict[str, Any]:
        token = await self.tools.auth("steer")
        owner, grant = str(token.subject), self.tools.grant(token)
        if not dry_run and not re.fullmatch(r"[A-Za-z0-9_.:-]{8,128}", key):
            raise RequestError("Send an idempotency key of 8 to 128 plain characters.")
        if len(changes or []) + int(rating_steering is not None) > AGENT_BATCH_SIZE:
            raise RequestError(f"Send up to {AGENT_BATCH_SIZE} steering choices at once.")
        # A scan can make a name ambiguous, or a follow change can remove its own
        # lookup row. Recover the original receipt before resolving any names again.
        original = [[c.model_dump() for c in changes or []], rating_steering]
        input_hash = digest(json.dumps(original, sort_keys=True))
        if not dry_run:
            receipt = await self.taste.store.fetchone(
                "SELECT input_hash, reply FROM taste_agent_requests WHERE owner_id=?"
                " AND agent_id=? AND request_key=?",
                [owner, grant, key],
            )
            if receipt:
                await self.tools.auth("steer")
                if receipt["input_hash"] != input_hash:
                    raise RequestError(
                        "This request key was already used for different choices.", 409
                    )
                return dict(json.loads(receipt["reply"]))
        targets = [await _target(self.taste, owner, c) for c in changes or []]
        await self.tools.auth("steer")
        try:
            result = await self.taste.steering.agent_changes(
                owner,
                grant,
                targets,
                rating_steering=rating_steering,
                idempotency_key=key,
                dry_run=dry_run,
                input_hash=input_hash,
            )
        except SteeringError as exc:
            raise RequestError(str(exc)) from None
        if dry_run and "ratings" not in token.scopes:
            # A preview must not act as a way to test which hides were explicit.
            for change in result["changes"]:
                if change["action"] in ("hide", "unhide"):
                    change["result"] = "valid"
        return result


def register_taste_tools(mcp: MCPServer, tools: Tools) -> None:
    taste = TasteTools(tools)
    read = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)

    @mcp.tool(annotations=read)
    async def get_taste(
        sections: list[str] | None = None, limit: int = 25, offset: int = 0
    ) -> CallToolResult:
        """Read taste with history permission when the user asks for personal context.
        Sections are artists, lately, genres, steering, follows, settings, hidden. Request
        ratings explicitly with Read ratings. Each section returns up to 100 items per page.
        Use basis.confidence to judge the evidence.
        """
        return await tools.guarded(lambda: taste.profile(sections, limit, offset))

    @mcp.tool(annotations=read)
    async def get_suggestions(
        count: int = 30,
        dial: int = 50,
        sources: list[str] | None = None,
        exclude: list[str] | None = None,
        seed_artists: list[str] | None = None,
        seed_songs: list[Suggestion] | None = None,
    ) -> CallToolResult:
        """Read up to 100 personal candidates with history permission. Use 20, 35, 50, 70
        or 85 for the target share from new artists. Sources are library, forgotten, deeper,
        similar, together, sound and love. Exclude song IDs or returned keys. Supply at most 20
        artist names and artist/title song seeds combined. Send chosen refs as create_playlist
        tracks, one {"ref": "..."} per song, in your order.
        """
        return await tools.guarded(
            lambda: taste.suggest(count, dial, sources, exclude, seed_artists, seed_songs)
        )

    @mcp.tool(annotations=read)
    async def get_playlist_feedback(
        request_id: str, offset: int = 0, limit: int = 100
    ) -> CallToolResult:
        """Read listening outcomes for any of the user's Shijhon playlists with status
        permission. Ratings need Read ratings. Page with offset and limit (1 to 100).
        A maybe_skipped song is uncertain. Draw no conclusions when listened is false.
        """
        return await tools.guarded(lambda: taste.feedback(request_id, offset, limit))

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False, open_world_hint=False
        )
    )
    async def steer(
        changes: list[Change] | None = None,
        rating_steering: bool | None = None,
        dry_run: bool = False,
        idempotency_key: str = "",
    ) -> CallToolResult:
        """Only on the user's request, change suggestions with the steer permission.
        Hide or unhide songs, albums and artists. Boost, suggest less or clear a preference
        for artists and genres. Always follow, stop following or restore automatic following
        for artists. rating_steering changes the switch, never a rating. Send up to 50 choices
        with an item_id or unambiguous name and optional note in the user's own words.
        Preview with dry_run. Without Read ratings, previews only validate hides and
        unhides. Keep the same key and input for retries.
        """
        return await tools.guarded(
            lambda: taste.steer(changes, rating_steering, dry_run, idempotency_key)
        )

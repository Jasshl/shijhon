"""Edit a frozen preview without starting a new run or touching a published playlist."""

from __future__ import annotations

import secrets
from typing import TYPE_CHECKING, Any

from shijhon.catalog.base import CatalogError
from shijhon.matching.normalize import fold
from shijhon.playlists import refresh
from shijhon.playlists.ai import validate
from shijhon.playlists.edits import KEPT, Edits, remembered
from shijhon.playlists.model import Connection, Definition, PlaylistError, Track
from shijhon.playlists.resolve import recording_isrcs

if TYPE_CHECKING:
    from shijhon.playlists.service import Playlists

STALE = "This preview changed. Reload the page before editing or publishing it."
UNAVAILABLE = "No other song fits this preview right now. You can undo the removal."


def protect(runs: list[dict[str, Any]]) -> None:
    """A rule change or deletion cannot stand in for reviewing an edited preview."""
    # Only the owner's first removal opens this record. An Undo or replacement
    # can empty it, while a daily cap refusal changes only the revision.
    if any(run["state"] == "preview" and "preview_gaps" in run["data"] for run in runs):
        raise PlaylistError("Publish or discard the edited preview before changing this mix.")


def controls(run: dict[str, Any] | None) -> dict[str, Any] | None:
    """Only generated selections. Explicit lists, editions and imports keep their order."""
    if not run or run["state"] != "preview":
        return None
    data = run["data"]
    mode = data.get("definition", {}).get("mode")
    if (
        mode not in ("discovery", "prompt")
        or data.get("agent")
        or data.get("intent")
        or data.get("restored_from")
        or data.get("clear_inbox")
    ):
        return None
    replace = mode == "discovery" or bool(data.get("curation", {}).get("alternatives"))
    replacement = None
    if undo := data.get("preview_replacement"):
        replacement = {
            "token": undo["token"],
            "previous": undo["gap"]["track"]["title"],
            "current": data["selected"][undo["position"]]["title"],
        }
    return {
        "revision": data.get("preview_revision", ""),
        "replacement": replacement,
        "removed": [
            {
                "token": token,
                "artist": gap["track"]["artist"],
                "title": gap["track"]["title"],
                "replace": replace,
            }
            for token, gap in reversed(data.get("preview_gaps", {}).items())
        ],
    }


def check_revision(run: dict[str, Any], form: dict[str, str]) -> None:
    """After an edit the same run and length can describe different music."""
    if run["state"] != "preview":
        return
    data = run["data"]
    if data.get("preview_revision", "") != form.get("revision", ""):
        raise PlaylistError(STALE)
    if form.get("action") == "publish" and not data.get("selected") and not data.get("clear_inbox"):
        raise PlaylistError("Choose at least one song before publishing.")


async def _current(
    service: Playlists, connection: Connection, mix_id: str, form: dict[str, str], mode: str
) -> tuple[dict[str, Any], Definition]:
    repo = service.repo
    mix = await repo.mix(mix_id, connection.user_id)
    rules = Definition.model_validate_json(mix["definition"])
    runs = await repo.runs(mix_id)
    if (
        rules.mode != mode
        or not runs
        or runs[0]["id"] != form.get("run")
        or not controls(runs[0])
        or Definition.model_validate(runs[0]["data"]["definition"]) != rules
        or not connection.same_settings(await repo.connection(connection.user_id))
    ):
        raise PlaylistError(STALE)
    run = runs[0]
    check_revision(run, form)
    await service.requests.guard(mix, {**run["data"], "actor": ""})
    return run, rules


def _remove(data: dict[str, Any], position: str) -> dict[str, Any]:
    selected = data["selected"]
    if not position.isdecimal() or len(position) > 3 or int(position) >= len(selected):
        raise PlaylistError(STALE)
    index = int(position)
    song = selected.pop(index)
    gaps = data.setdefault("preview_gaps", {})
    # Keep absolute positions, including the other gaps. Undo and replacement
    # can then fill open places in any order, even after a restart.
    for other in sorted(g["index"] for g in gaps.values()):
        if other <= index:
            index += 1
    release = next((r for r in data["releases"] if r["ref"] == song.get("release")), None)
    native = data["native_ids"].pop(int(position)) if data.get("native_ids") else ""
    needed = {s.get("release") for s in selected}
    data["releases"] = [r for r in data["releases"] if r["ref"] in needed]
    return {"index": index, "track": song, "release": release, "native": native}


def _fill(
    data: dict[str, Any],
    gap: dict[str, Any],
    song: dict[str, Any],
    release: dict[str, Any] | None,
    native: str = "",
) -> int:
    gaps = data["preview_gaps"]
    position = int(gap["index"])
    index = position - sum(1 for g in gaps.values() if g["index"] < position)
    if native and len(data["native_ids"]) == len(data["selected"]):
        data["native_ids"].insert(index, native)
    else:
        # A partial map is unsafe on recovery. A newly chosen song goes
        # through the ordinary publication checks, including the daily cap.
        data["native_ids"] = []
    data["selected"].insert(index, song)
    if release:
        approved = {r["ref"]: r for r in data["releases"]}
        # A new lookup must never silently reapprove the album of another
        # selection, including a song whose Undo is still available.
        for other in [approved.get(release["ref"]), *(g["release"] for g in gaps.values())]:
            if other and other["ref"] == release["ref"] and other != release:
                raise PlaylistError("This release changed. Generate a fresh preview.")
        approved[release["ref"]] = release
        data["releases"] = [approved[ref] for ref in sorted(approved)]
    return index


def _undo_replacement(data: dict[str, Any], undo: dict[str, Any]) -> None:
    """Only the last replacement can be undone. Its place has not moved."""
    chosen = _remove(data, str(undo["position"]))["track"]
    gap = undo["gap"]
    data["native_ids"] = undo["prepared"]
    _fill(data, gap, gap["track"], gap["release"], gap["native"])
    data["preview_excluded"].pop()
    if "option" in undo:
        # Return the resolved candidate and its facts to the same place in
        # the list of alternatives, without asking the model or the catalog.
        curation = data["curation"]
        details = curation["songs"].pop(chosen["id"])
        facts = {**details["facts"], "source": details["source"]}
        curation["alternatives"].insert(undo["option"], {"track": chosen, "facts": facts})


def after_refusals(data: dict[str, Any], selected: list[Track], refused: dict[str, str]) -> None:
    """Preparation can return a shorter selection to review. Keep Undo in order."""
    data["preview_revision"] = secrets.token_urlsafe(16)
    data.pop("preview_replacement", None)
    if data.get("agent") or data.get("definition", {}).get("mode") not in ("discovery", "prompt"):
        return
    gaps = sorted(data.get("preview_gaps", {}).values(), key=lambda gap: gap["index"])
    for pos, gap in enumerate(gaps):
        before = selected[: gap["index"] - pos]
        gap["index"] -= sum(track.id in refused for track in before)
    kept = {s.release for s in selected if s.id not in refused}
    data["releases"] = [r for r in data.get("releases", []) if r["ref"] in kept]
    _coverage(data)


def published(data: dict[str, Any]) -> None:
    """Keep the published edition free of private alternatives and undo history."""
    for key in ("preview_gaps", "preview_revision", "preview_excluded", "preview_replacement"):
        data.pop(key, None)
    curation = data.get("curation", {})
    curation.pop("alternatives", None)
    if songs := curation.get("songs"):
        kept = {song["id"] for song in data["selected"]}
        curation["songs"] = {key: value for key, value in songs.items() if key in kept}


async def _alternative(
    service: Playlists,
    connection: Connection,
    mix_id: str,
    rules: Definition,
    data: dict[str, Any],
    token: str,
) -> Track:
    # Keep the other songs' places reserved for Undo too. Replacing a song
    # must not silently consume another one's place under the artist cap.
    kept = [Track.model_validate(t) for t in data["selected"]]
    kept.extend(
        Track.model_validate(gap["track"])
        for key, gap in data["preview_gaps"].items()
        if key != token
    )
    removed = Track.model_validate(data["preview_gaps"][token]["track"])
    exclude = {item for song in data.get("preview_excluded", []) for item in song}
    exclude.update(_identities(removed, rules))
    edits = await remembered(service.repo.store, mix_id)
    if rules.mode == "prompt":
        return await _described(service, connection.user_id, rules, data, kept, exclude, edits)
    if rules.new_from_artists:
        picks, _ = await refresh.from_artists(
            service, connection, rules, edits, retained=kept, exclude=exclude
        )
    else:
        from shijhon.playlists import discovery

        listens, _, recent, repeats = await discovery.history_inputs(
            service, connection, rules, mix_id
        )
        picks, _ = await discovery.discover(
            service,
            connection,
            rules.model_copy(update={"ai": False, "brief": ""}),
            listens,
            recent=recent,
            repeats=repeats,
            edits=edits,
            retained=kept,
            exclude=exclude,
        )
    if not picks:
        raise PlaylistError(UNAVAILABLE)
    return picks[0]


def _identities(song: Track, rules: Definition) -> set[str]:
    identities = {song.id, song.key, *recording_isrcs(song)}
    if rules.new_from_artists and song.release:
        identities.add(song.release)
    return identities


async def _described(
    service: Playlists,
    owner: str,
    rules: Definition,
    data: dict[str, Any],
    kept: list[Track],
    exclude: set[str],
    edits: Edits,
) -> Track:
    alternatives = data.get("curation", {}).get("alternatives", [])
    options = [Track.model_validate(item["track"]) for item in alternatives]
    for song in kept:
        exclude.update(_identities(song, rules))
    hidden = await service.taste.steering.hidden_tracks(owner, options) if service.taste else set()
    for song in options:
        if (
            song.id not in hidden
            and not exclude.intersection(_identities(song, rules))
            and not edits.leaves_out(song.key, song.id)
            and sum(fold(t.artist) == fold(song.artist) for t in kept) < rules.max_per_artist
        ):
            return song
    raise PlaylistError(UNAVAILABLE)


def _coverage(data: dict[str, Any]) -> None:
    curation = data.get("curation", {})
    if coverage := curation.get("coverage"):
        facts = [curation["songs"].get(s["id"], {}).get("facts", {}) for s in data["selected"]]
        coverage.update(
            songs=len(facts),
            with_sound=sum("sound" in f for f in facts),
            with_tags=sum("tags" in f for f in facts),
        )


async def edit(
    service: Playlists,
    connection: Connection,
    mix_id: str,
    form: dict[str, str],
    *,
    mode: str = "discovery",
) -> None:
    """Make one durable edit. The original intent, baseline and schedule stay frozen."""
    action, token = form.get("action"), form.get("token", "")
    if action == "replace":
        # History and catalog reads need not block other dashboard actions.
        # Recheck the revision and use the latest schedule after those reads.
        run, rules = await _current(service, connection, mix_id, form, mode)
        if token not in run["data"].get("preview_gaps", {}):
            raise PlaylistError(STALE)
        try:
            pick = await _alternative(service, connection, mix_id, rules, run["data"], token)
            fresh = await service.freeze(
                rules, [pick], "", "", history_from=0, history_count=0, skipped=0
            )
        except CatalogError as exc:
            raise PlaylistError("The catalog is unavailable. Try a replacement later.") from exc

    async with service.changes:
        run, rules = await _current(service, connection, mix_id, form, mode)
        data = run["data"]
        undo = data.pop("preview_replacement", None)
        gaps = data.setdefault("preview_gaps", {})
        if action == "remove":
            gaps[secrets.token_urlsafe(16)] = _remove(data, form.get("position", ""))
        elif action == "undo_remove" and undo and undo["token"] == token:
            _undo_replacement(data, undo)
        elif action == "undo_remove" and token in gaps:
            gap = gaps.pop(token)
            _fill(data, gap, gap["track"], gap["release"], gap["native"])
        elif action == "replace" and token in gaps:
            edits = await remembered(service.repo.store, mix_id)
            if edits.leaves_out(pick.key, pick.id) or (
                service.taste
                and await service.taste.steering.hidden_tracks(connection.user_id, [pick])
            ):
                raise PlaylistError(UNAVAILABLE)
            if pick.release and not fresh["releases"]:
                raise PlaylistError("The catalog is unavailable. Try a replacement later.")
            gap = gaps.pop(token)
            prepared = data.get("native_ids", [])
            index = _fill(data, gap, pick.model_dump(), next(iter(fresh["releases"]), None))
            data["preview_replacement"] = {
                "token": secrets.token_urlsafe(16),
                "gap": gap,
                "position": index,
                "prepared": prepared,
            }
            skipped = data.get("preview_excluded", [])
            skipped.append(sorted(_identities(Track.model_validate(gap["track"]), rules)))
            # One extra place for the song whose replacement can be undone.
            data["preview_excluded"] = skipped[-(KEPT + 1) :]
            if rules.mode == "prompt":
                curation = data["curation"]
                options = curation["alternatives"]
                option = next(i for i, t in enumerate(options) if t["track"]["id"] == pick.id)
                data["preview_replacement"]["option"] = option
                facts = options.pop(option)["facts"]
                curation["songs"][pick.id] = {"source": facts.pop("source"), "facts": facts}
        else:
            raise PlaylistError(STALE)
        if data["selected"]:
            validate([Track.model_validate(t) for t in data["selected"]], rules, partial=True)
        _coverage(data)
        data.pop("confirm_short", None)
        # Taking over a scheduled shortfall makes this a manual review. Only
        # untouched automatic previews can expire when the schedule comes due.
        data.update(
            actor="", publish_after_generation=False, preview_revision=secrets.token_urlsafe(16)
        )
        refresh.completion(data, rules, await service.preferences(connection.user_id))
        await service.repo.update(run["id"], "preview", data)

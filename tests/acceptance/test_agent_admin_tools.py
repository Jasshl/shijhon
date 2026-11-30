"""An administrator's agent: the Library page's lists of albums owned in part read, and an
album's action taken through the dashboard's own actions, and the server's status, over a
disposable Navidrome with the demo catalog's records replayed (as in ``test_Q_library``).

Above all, who may: an account that is a Navidrome administrator at the moment of the
call, whose grant holds the permission. Each test uses albums of its own."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any

import anyio
import httpx
import pytest

from shijhon.agents.admin import NOT_ADMIN
from shijhon.delivery.sources import Attention
from shijhon.fill.fills import SPLIT
from tests.acceptance.test_Q_library import (
    IRON,
    SALT,
    STONES,
    WOLVES,
    album_id,
    elsewhere,
    library_world,
    match,
    outcome,
    owned,
    view_all,
    wait_for_result,
)
from tests.conftest import NavidromeFactory
from tests.harness.agents import call_tool, connect_agent, consent_page
from tests.harness.dashboard import Browser
from tests.harness.delivery import DeliveryWorld
from tests.harness.navidrome import ADMIN_PASSWORD, ADMIN_USER, NavidromeInstance

SCOPE = "demo.xx"
CHECKED = elsewhere("Northern Hits")
LISTED = elsewhere("Northern Hits Two")  # left as it is
DEMOTED = elsewhere("Northern Hits Three")
REPLAYED = elsewhere("Northern Hits Four")
MATCHED = [SALT, STONES, IRON, WOLVES, CHECKED, LISTED, DEMOTED, REPLAYED]
WAITING = owned("Corin Vale", "Tide Tables")  # its actions wait; seeded by its test
RACED = owned("Corin Vale", "Tide Tables Two")
RACED_OTHER = owned("Corin Vale", "Tide Tables Three")
PART = owned("Jonah Fairbanks", "wild stones (Remastered)")
LOOKED = owned("Ines Calder", "Low Winter Sun")
SEEDED = [WAITING, RACED, RACED_OTHER, PART, LOOKED]
LISTENER = ("listener", "listener-password")
DEPUTY = ("deputy", "deputy-password")
World = tuple[DeliveryWorld, Browser, dict[str, str]]


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[World]:
    users: dict[str, str] = {}

    def accounts(nd: NavidromeInstance) -> None:
        users.update({LISTENER[0]: nd.create_user(*LISTENER), DEPUTY[0]: nd.create_user(*DEPUTY)})
        # A second administrator, to demote and promote (made one after it has its library).
        deputy = nd.native("GET", f"user/{users[DEPUTY[0]]}").json()
        nd.native("PUT", f"user/{users[DEPUTY[0]]}", json={**deputy, "isAdmin": True})

    tmp = tmp_path_factory.mktemp("agent-admin")
    with library_world(
        navidrome_factory, tmp, [*MATCHED, *SEEDED], usage=False, agents=True, before=accounts
    ) as w:
        view_all(w, MATCHED)
        # (More agents connect here than one address may within the limits' window.)
        for attempts in ("register_attempts", "authorize_attempts", "login_attempts"):
            getattr(w.app.agents, attempts).limit = 10_000
        browser = Browser(w.server.base_url)
        yield w, browser, users
        browser.close()


def connect(world: World, account: tuple[str, str], scopes: str, name: str) -> dict[str, Any]:
    w, browser, _ = world
    return connect_agent(browser.http, w.server.base_url, *account, scopes, client_name=name)


def tool(world: World, token: str, name: str, **arguments: Any) -> dict[str, Any]:
    w, browser, _ = world
    status, answer = call_tool(browser.http, w.server.base_url, token, name, arguments)
    assert status == 200
    return answer


def tool_later(
    pool: ThreadPoolExecutor, world: World, token: str, name: str, **arguments: Any
) -> Future[dict[str, Any]]:
    """A tool call under way in a thread of its own (with its own connection)."""
    w = world[0]

    def call() -> dict[str, Any]:
        with httpx.Client(timeout=60) as http:
            status, answer = call_tool(http, w.server.base_url, token, name, arguments)
        return {"status": status, **answer}

    return pool.submit(call)


class LockHeld:
    """One of the fills' locks held in the app's own loop until released: what an action
    for that album waits for."""

    def __init__(self, w: DeliveryWorld, key: str) -> None:
        fills = w.services.fills
        assert fills is not None
        self.release = threading.Event()
        taken = threading.Event()

        async def hold() -> None:
            async with fills._locks.hold(key):
                taken.set()
                await anyio.to_thread.run_sync(self.release.wait)

        self.task = asyncio.run_coroutine_threadsafe(hold(), w.server.config.app.loop)
        assert taken.wait(30)

    def free(self) -> None:
        self.release.set()
        self.task.result(30)


def end_access(world: World, how: str, name: str) -> None:
    """The agent connection ``name`` may no longer act, from now on."""
    w = world[0]
    store = w.services.store
    if how == "demoted":
        set_admin(world, DEPUTY[0], False)
        return
    sql = {
        "revoked": "UPDATE playlist_agent_tokens SET revoked=1 WHERE name=?",
        "permission removed": "UPDATE playlist_agent_tokens SET scopes='[\"status\"]' WHERE name=?",
        "client removed": "DELETE FROM agent_oauth_clients WHERE id IN"
        " (SELECT oauth_client FROM playlist_agent_tokens WHERE name=?)",
    }[how]
    w.server.call(lambda: store.execute(sql, [name]))


def match_row(w: DeliveryWorld, ident: str) -> dict[str, Any] | None:
    row = w.server.call(
        lambda: w.services.store.fetchone(
            "SELECT * FROM album_matches WHERE album_id = ? AND scope = ?", [ident, SCOPE]
        )
    )
    return dict(row) if row is not None else None


def put_row(w: DeliveryWorld, row: dict[str, Any]) -> None:
    """A match as it was (a test that changed it puts it back)."""

    async def write() -> None:
        await w.services.store.execute(
            f"INSERT OR REPLACE INTO album_matches ({', '.join(row)})"  # noqa: S608
            f" VALUES ({', '.join('?' * len(row))})",
            list(row.values()),
        )

    w.server.call(write)


def seed(w: DeliveryWorld, album: Any, outcome_: str, reason: str = "", **more: Any) -> str:
    ident = album_id(w, album.title)

    async def write() -> None:
        await w.services.store.execute(
            "INSERT OR REPLACE INTO album_matches (album_id, scope, outcome, reason,"
            " checked_at, title, artist, release_ref, owned_songs) VALUES (?, ?, ?, ?, ?, ?, ?,"
            " ?, 1)",
            [ident, SCOPE, outcome_, reason, time.time(), album.title, album.artist,
             more.get("release_ref")],
        )  # fmt: skip

    w.server.call(write)
    return ident


def forget(w: DeliveryWorld, *albums: Any) -> None:
    async def delete() -> None:
        for album in albums:
            await w.services.store.execute(
                "DELETE FROM album_matches WHERE album_id = ?", [album_id(w, album.title)]
            )

    w.server.call(delete)


def settled(world: World, token: str, album: str) -> dict[str, Any]:
    """The album's last action once it is no longer running."""
    deadline = time.monotonic() + 120
    while True:
        answer = tool(world, token, "get_album_completion", album_id=album)
        if answer.get("last_action", {}).get("state") != "running":
            return answer
        assert time.monotonic() < deadline, "the background action did not finish"
        time.sleep(0.2)


def set_admin(world: World, user: str, admin: bool) -> None:
    w, _, users = world
    account = w.nd.native("GET", f"user/{users[user]}").json()
    w.nd.native("PUT", f"user/{users[user]}", json={**account, "isAdmin": admin})


def listed(world: World, token: str, which: str) -> dict[str, dict[str, Any]]:
    answer = tool(world, token, "get_album_completion", list=which)
    assert answer["ok"] and answer["list"] == which, answer
    return {album["title"]: album for album in answer["albums"]}


def test_an_administrators_agent_reads_the_lists_and_acts_on_albums(world: World) -> None:
    w, _, _ = world
    token = connect(world, (ADMIN_USER, ADMIN_PASSWORD), "admin", "Settler")["access_token"]
    first = tool(world, token, "get_album_completion")  # needs a look, by default
    assert first["ok"] and first["list"] == "needs_a_look" and first["page"] == 1
    assert first["catalog_resting"] is False
    completed = listed(world, token, "completed")
    stones = completed[STONES.title]
    assert stones["album_id"] == album_id(w, STONES.title) and stones["artist"] == STONES.artist
    assert stones["owned_songs"] == 1 and stones["release_tracks"] == 9
    assert stones["edition"]["description"] == "wild stones, 2010, 9 songs"
    assert stones["edition_chosen"] == "Shijhon chose it among several that fit."
    assert stones["songs_added"] is False and stones["added_songs_used"] is False
    [other] = stones["other_editions"]
    assert other["release"] != stones["edition"]["release"]
    assert other["description"] == "wild stones, 2010, 9 songs"
    assert stones["actions"] == ["change_edition", "dont_complete"]
    salt = completed[SALT.title]
    assert salt["edition_chosen"] == "The edition that fits your files best."
    assert all(", " in e["description"] for e in salt["other_editions"])
    not_completed = listed(world, token, "not_completed")
    row = not_completed[LISTED.title]
    assert row["why"] == "Found only on other albums" and row["detail"]
    assert row["actions"] == ["check_again"] and row["owned_songs"] == 1
    # No Don't complete for them, and no edition to choose: said with the list.
    whole = tool(world, token, "get_album_completion", list="not_completed")
    assert "no edition to choose" in whole["note"]
    assert "Don't complete is not offered" in whole["note"]

    # Don't complete, nothing added: done at once, through the page's own action.
    iron = album_id(w, IRON.title)
    before = match_row(w, iron)
    assert before is not None
    try:
        answer = tool(
            world, token, "change_album_completion", album_id=iron, action="dont_complete",
            idempotency_key="dont-iron-wolves",
        )  # fmt: skip
        assert answer["ok"] and answer["result"]["state"] == "finished", answer
        assert "is left with its own songs" in answer["result"]["message"]
        assert outcome(w, IRON) == "kept"
        read = tool(world, token, "get_album_completion", album_id=iron)
        assert read["list"] == "not_completed" and "last_action" not in read
        assert listed(world, token, "not_completed")[IRON.title]["actions"] == ["complete_again"]
        # Complete again: in the background, with the page's own result.
        answer = tool(
            world, token, "change_album_completion", album_id=iron, action="complete_again",
            idempotency_key="again-iron-wolves",
        )  # fmt: skip
        assert answer["ok"] and answer["result"]["state"] in ("running", "finished"), answer
        if answer["result"]["state"] == "running":
            assert "get_album_completion" in answer["next"]
        after = settled(world, token, iron)
        assert after["list"] == "completed" and after["last_action"]["state"] == "finished"
        assert "is completed now" in after["last_action"]["message"]
    finally:
        put_row(w, before)

    # Change edition: one of the other editions, in the background; only its match changes.
    ident = album_id(w, STONES.title)
    before = match_row(w, ident)
    assert before is not None
    try:
        answer = tool(
            world, token, "change_album_completion", album_id=ident, action="change_edition",
            release=other["release"], idempotency_key="edition-wild-stones",
        )  # fmt: skip
        assert answer["ok"] and answer["result"]["state"] in ("running", "finished"), answer
        after = settled(world, token, ident)
        assert after["last_action"]["state"] == "finished"
        assert "is shown complete with" in after["last_action"]["message"]
        assert (match_row(w, ident) or {})["release_ref"] == other["release"]
        # The same key does not start the action again; other input under it is refused.
        again = tool(
            world, token, "change_album_completion", album_id=ident, action="change_edition",
            release=other["release"], idempotency_key="edition-wild-stones",
        )  # fmt: skip
        assert again["ok"] and again["replayed"] is True and "next" not in again
        assert again["result"] == after["last_action"]  # the result of the action it started
        conflict = tool(
            world, token, "change_album_completion", album_id=ident, action="dont_complete",
            idempotency_key="edition-wild-stones",
        )  # fmt: skip
        assert conflict["ok"] is False and conflict["error"]["code"] == "conflict"
    finally:
        put_row(w, before)

    # Only an edition the album lists; change_edition needs one, the others take none.
    wrong = tool(
        world, token, "change_album_completion", album_id=ident, action="change_edition",
        release="demo:999999999", idempotency_key="edition-unlisted-one",
    )  # fmt: skip
    assert wrong["ok"] and wrong["result"]["state"] == "refused"
    assert "choose one of the other editions listed for it" in wrong["result"]["message"]
    for arguments in (
        {"action": "change_edition"},
        {"action": "dont_complete", "release": other["release"]},
        {"action": "fill"},
        {"action": "keep"},
        {"action": "rematch"},
    ):
        refused = tool(
            world, token, "change_album_completion", album_id=ident,
            idempotency_key="invalid-input-1", **arguments,
        )  # fmt: skip
        assert refused.get("ok") is not True, arguments
    # An action that is not for the album: refused, and said why.
    notfor = tool(
        world, token, "change_album_completion", album_id=ident, action="complete_again",
        idempotency_key="not-for-this-album",
    )  # fmt: skip
    assert notfor["result"]["state"] == "refused"
    assert "Complete again is for albums an administrator chose" in notfor["result"]["message"]
    assert outcome(w, STONES) == "deferred"

    # Check again: no files added, and the page's sentence about the result.
    checked = album_id(w, CHECKED.title)
    tool(
        world, token, "change_album_completion", album_id=checked, action="check_again",
        idempotency_key="check-northern-hits",
    )  # fmt: skip
    after = settled(world, token, checked)
    assert "is not completed: found only on other albums." in after["last_action"]["message"]
    assert after["list"] == "not_completed" and outcome(w, CHECKED) == "none"


def test_refusals_for_a_part_and_for_added_songs_nobody_can_tell_the_use_of(
    world: World,
) -> None:
    """A part of another album's release is acted on through that album; songs added to an
    album are taken out only where Shijhon can tell whether anyone used them."""
    w, _, _ = world
    token = connect(world, (ADMIN_USER, ADMIN_PASSWORD), "admin", "Refused")["access_token"]
    stones = album_id(w, STONES.title)
    part = seed(w, PART, "review", f"part of Jonah Fairbanks - wild stones (album {stones}):"
                " shown complete there", release_ref="demo:900000133")  # fmt: skip
    try:
        answer = tool(
            world, token, "change_album_completion", album_id=part, action="check_again",
            idempotency_key="a-part-checked",
        )  # fmt: skip
        assert answer["result"]["state"] == "refused"
        assert (
            "is part of another album's release: act on that album" in (answer["result"]["message"])
        )
        read = tool(world, token, "get_album_completion", album_id=part)
        assert read["list"] is None  # (no list's: said on its album)
        [row] = [a for a in listed(world, token, "completed").values() if a["album_id"] == stones]
        assert row["also_plays_songs_from"] == [PART.title]
    finally:
        forget(w, PART)
    wolves = album_id(w, WOLVES.title)
    fills = w.services.fills
    assert fills is not None
    if outcome(w, WOLVES) == "deferred":
        w.server.call(lambda: fills.fill_album(wolves, "a test's first use"), timeout=120)
    assert outcome(w, WOLVES) == "filled"
    row = listed(world, token, "completed")[WOLVES.title]
    assert row["songs_added"] is True and row["added_songs_used"] is False
    for action, more in (("dont_complete", {}), ("change_edition", {})):
        if action == "change_edition":
            more = {"release": row["other_editions"][0]["release"]}
        answer = tool(
            world, token, "change_album_completion", album_id=wolves, action=action,
            idempotency_key=f"no-usage-{action}".replace("_", "-"), **more,
        )  # fmt: skip
        assert answer["result"]["state"] == "refused", (action, answer)
        assert "Shijhon cannot see whether anyone uses its songs" in answer["result"]["message"]
    assert outcome(w, WOLVES) == "filled"


def test_the_status_says_what_needs_an_administrator_and_nothing_private(world: World) -> None:
    w, _, _ = world
    token = connect(world, (ADMIN_USER, ADMIN_PASSWORD), "admin", "Reader")["access_token"]
    seed(w, LOOKED, "review", SPLIT)
    addon = w.addon("status-addon")
    source = w.add_source(addon)
    try:
        answer = tool(world, token, "get_server_status")
        assert answer["ok"], answer
        assert answer["versions"]["shijhon"] and answer["versions"]["navidrome"]
        assert (
            answer["versions"]["database_schema"] == answer["versions"]["database_schema_expected"]
        )
        assert answer["navidrome"]["state"] == "answering" and answer["navidrome"]["albums"] >= 1
        assert answer["catalog"]["state"] in ("ok", "resting")
        assert answer["albums_needing_a_look"] >= 1 and "review_list" not in answer
        assert any("a look on the Library page" in line for line in answer["needs_attention"]), (
            answer["needs_attention"]
        )
        assert answer["cleanup"]["mode"] in ("off", "dry_run", "on")
        assert answer["restart"] == {"pending": False, "settings": []}
        assert [a["name"] for a in answer["addons"]] == ["status-addon"]
        # No address, credential or account: not the add-on's, Navidrome's or the catalog's.
        text = json.dumps(answer)
        assert addon.base_url not in text and "127.0.0.1" not in text and "://" not in text
        assert ADMIN_USER not in text and ADMIN_PASSWORD not in text
        assert LISTENER[0] not in text and DEPUTY[0] not in text
        listed_look = tool(world, token, "get_album_completion")
        [row] = [a for a in listed_look["albums"] if a["title"] == LOOKED.title]
        assert row["question"] == "Navidrome kept the added songs apart from this album"
        assert row["suggested_action"] == "check_again"
        assert row["actions"] == ["check_again", "dont_complete"]

        # An add-on that needs its operator names its page only when that is a plain
        # address.
        sources = w.services.sources

        def needing(page: str | None) -> dict[str, Any]:
            sources._attention[source] = Attention("sign_in", page, time.time())
            [item] = tool(world, token, "get_server_status")["addons"]
            return dict(item)

        try:
            plain = needing("https://addon.invalid/sign-in")
            assert plain == {
                "name": "status-addon",
                "state": "needs_sign_in",
                "sign_in_page": "https://addon.invalid/sign-in",
            }
            for private in (
                "https://addon.invalid/sign-in?key=secret-value",
                "https://addon.invalid/sign-in#secret-value",
                "https://someone:secret-value@addon.invalid/sign-in",
                "https://someone@addon.invalid/sign-in",
                "https://addon.invalid/sign-in?",
            ):
                item = needing(private)
                assert item == {"name": "status-addon", "state": "needs_sign_in"}, private
            said = tool(world, token, "get_server_status")
            assert any(
                "status-addon needs its operator" in line for line in said["needs_attention"]
            )
            assert "secret-value" not in json.dumps(said)
        finally:
            sources._attention.pop(source, None)
    finally:
        forget(w, LOOKED)
        w.clear_sources()


def test_administration_needs_the_permission_and_an_administrator_now(world: World) -> None:
    w, browser, users = world
    base = w.server.base_url
    store = w.services.store
    ident = album_id(w, DEMOTED.title)
    calls: list[tuple[str, dict[str, Any]]] = [
        ("get_album_completion", {}),
        ("get_album_completion", {"album_id": ident}),
        ("change_album_completion", {"album_id": ident, "action": "check_again",
                                     "idempotency_key": "not-allowed-check"}),
        ("get_server_status", {}),
    ]  # fmt: skip

    def refused(token: str, code: str) -> None:
        for name, arguments in calls:
            answer = tool(world, token, name, **arguments)
            assert answer["ok"] is False and answer["error"]["code"] == code, (name, answer)
            # Nothing of the installation in a refusal.
            assert "Esme Ashdown" not in str(answer) and "versions" not in answer
        assert outcome(w, DEMOTED) == "none"
        assert w.app.dashboard.jobs.latest(ident) is None

    # An administrator's grant without the permission: said, with what is missing.
    narrow = connect(world, (ADMIN_USER, ADMIN_PASSWORD), "create status library", "Narrow")
    refused(narrow["access_token"], "permission_required")
    missing = tool(world, narrow["access_token"], "get_server_status")["error"]
    assert missing["missing_permissions"] == ["admin"]
    feature = tool(world, narrow["access_token"], "get_capabilities")["features"]
    assert feature["server_administration"]["permitted"] is False
    assert feature["server_administration"]["ready"] is False
    assert feature["server_administration"]["tools"] == [
        "get_album_completion",
        "change_album_completion",
        "get_server_status",
    ]

    # An account that is no administrator is not offered the permission, and cannot take
    # it by sending the field anyway.
    location, page, csrf = consent_page(
        browser.http, base, *LISTENER, "create status admin", "Listener's agent"
    )
    assert 'name="scope_create"' in page and 'name="scope_admin"' not in page
    forced = browser.http.post(
        location,
        data={"csrf": csrf, "action": "allow", "scope_create": "true", "scope_admin": "true"},
    )
    assert forced.status_code == 400 and "agent-return" not in forced.text
    # One whose grant says so all the same (as if it had been an administrator): refused
    # at the call, by what Navidrome says now.
    guest = connect(world, LISTENER, "create status", "Guest")

    async def widen() -> None:
        scopes = json.dumps(["create", "status", "admin"])
        await store.execute(
            "UPDATE playlist_agent_tokens SET scopes=? WHERE owner=?", [scopes, users["listener"]]
        )
        await store.execute(
            "UPDATE agent_oauth_tokens SET scopes=? WHERE grant_id IN"
            " (SELECT id FROM playlist_agent_tokens WHERE owner=?)",
            [scopes, users["listener"]],
        )

    w.server.call(widen)
    assert "admin" in tool(world, guest["access_token"], "get_capabilities")["permissions"]
    refused(guest["access_token"], "administrator_required")
    feature = tool(world, guest["access_token"], "get_capabilities")["features"]
    assert feature["server_administration"]["administrator"] is False
    assert feature["server_administration"]["ready"] is False

    # An administrator is offered it, cleared, in the page's words; with it, the tools
    # work - until the account is demoted in Navidrome, with no new sign-in in between, and
    # again once it is promoted back.
    _, page, _ = consent_page(browser.http, base, *DEPUTY, "create status admin", "Offer")
    offered = page.split('name="scope_admin"', 1)[1].split(">", 1)[0]
    assert "checked" not in offered and "Navidrome administrator" in page
    assert "decide how partly owned albums are completed" in page
    assert "review list" not in page
    deputy = connect(world, DEPUTY, "create status admin", "Deputy")["access_token"]
    assert tool(world, deputy, "get_server_status")["ok"] is True
    assert tool(world, deputy, "get_album_completion")["ok"] is True
    feature = tool(world, deputy, "get_capabilities")["features"]["server_administration"]
    assert feature["administrator"] is True and feature["ready"] is True
    set_admin(world, DEPUTY[0], False)
    try:
        refused(deputy, "administrator_required")
        feature = tool(world, deputy, "get_capabilities")["features"]["server_administration"]
        assert feature["permitted"] is True and feature["administrator"] is False
        assert feature["ready"] is False
    finally:
        set_admin(world, DEPUTY[0], True)
    assert tool(world, deputy, "get_server_status")["ok"] is True

    # A revoked grant: no tool answers.
    revoking = connect(world, DEPUTY, "create status admin", "Revoked")["access_token"]
    assert tool(world, revoking, "get_server_status")["ok"] is True

    async def revoke() -> None:
        await store.execute(
            "UPDATE playlist_agent_tokens SET revoked=? WHERE name='Revoked'", [time.time()]
        )

    w.server.call(revoke)
    for name, arguments in calls:
        status, answer = call_tool(browser.http, base, revoking, name, arguments)
        assert status == 401 and answer == {}, name
    assert outcome(w, DEMOTED) == "none"


@pytest.mark.parametrize("how", ["revoked", "demoted", "client removed"])
def test_a_change_under_way_stops_when_the_agent_may_no_longer_act(world: World, how: str) -> None:
    w, _, _ = world
    name = f"Stopped {how}"
    token = connect(world, DEPUTY, "admin", name)["access_token"]
    fills = w.services.fills
    assert fills is not None
    ident = album_id(w, SALT.title)
    before = match_row(w, ident)
    assert before is not None and before["outcome"] == "deferred"
    row = listed(world, token, "completed")[SALT.title]
    release = row["other_editions"][0]["release"]
    go = threading.Event()
    change = fills.change_edition

    async def held(album: str, ref: str, *args: Any, **more: Any) -> Any:
        # The change has started; the agent's access ends before it decides anything.
        await anyio.to_thread.run_sync(go.wait)
        return await change(album, ref, *args, **more)

    fills.change_edition = held  # type: ignore[method-assign]
    try:
        answer = tool(
            world, token, "change_album_completion", album_id=ident, action="change_edition",
            release=release, idempotency_key=f"change-while-{how}".replace(" ", "-"),
        )  # fmt: skip
        assert answer["ok"] and answer["result"]["state"] == "running", answer
        end_access(world, how, name)
        go.set()
        job = wait_for_result(w, SALT)
    finally:
        go.set()
        fills.change_edition = change  # type: ignore[method-assign]
        set_admin(world, DEPUTY[0], True)
    assert job.ok is False and NOT_ADMIN in job.message, job
    assert match_row(w, ident) == before


def test_a_change_outlasts_the_token_it_was_asked_with(world: World) -> None:
    """Tokens are replaced every hour; the agent's grant, not the call's token, is what an
    action under way is checked against."""
    w, _, _ = world
    token = connect(world, DEPUTY, "admin", "Refreshed")["access_token"]
    fills = w.services.fills
    assert fills is not None
    ident = album_id(w, SALT.title)
    row = listed(world, token, "completed")[SALT.title]
    release = row["other_editions"][0]["release"]
    go = threading.Event()
    change = fills.change_edition

    async def held(album: str, ref: str, *args: Any, **more: Any) -> Any:
        await anyio.to_thread.run_sync(go.wait)
        await w.services.engine._writable()  # where a write asks before it starts
        await fills._decidable()  # ... and before it records a decision
        return SimpleNamespace(outcome="deferred", removed=0, added=11, reason="")

    async def replace_token() -> None:
        await w.services.store.execute(
            "DELETE FROM agent_oauth_tokens WHERE kind='access' AND grant_id IN"
            " (SELECT id FROM playlist_agent_tokens WHERE name='Refreshed')"
        )

    fills.change_edition = held  # type: ignore[method-assign]
    try:
        answer = tool(
            world, token, "change_album_completion", album_id=ident, action="change_edition",
            release=release, idempotency_key="change-past-its-token",
        )  # fmt: skip
        assert answer["ok"] and answer["result"]["state"] == "running", answer
        w.server.call(replace_token)
        go.set()
        job = wait_for_result(w, SALT)
    finally:
        go.set()
        fills.change_edition = change  # type: ignore[method-assign]
    assert job.ok is True and "is shown complete with" in job.message, job
    assert outcome(w, SALT) == "deferred"


WAITS = ["dont_complete", "check_again", "check_again before recording"]


@pytest.mark.parametrize("wait", WAITS)
@pytest.mark.parametrize("how", ["revoked", "permission removed", "demoted"])
def test_a_decision_is_not_changed_once_the_agent_may_no_longer_act(
    world: World, how: str, wait: str
) -> None:
    """Don't complete and Check again wait - for the album's locks, for Navidrome, for the
    catalog - and are asked about again after each wait, immediately before a decision is
    recorded: an agent whose access ended meanwhile changes nothing more."""
    w, _, _ = world
    name = f"Waiting {how} {wait}"
    token = connect(world, DEPUTY, "admin", name)["access_token"]
    fills = w.services.fills
    assert fills is not None
    action = "dont_complete" if wait == "dont_complete" else "check_again"
    ident = seed(w, WAITING, "deferred" if action == "dont_complete" else "none",
                 "no release has every owned track (1 looked at)")  # fmt: skip
    before = match_row(w, ident)
    entered, go = threading.Event(), threading.Event()
    original = {"dont": fills.dont_complete, "again": fills.check_again,
                "group": fills._match_group}  # fmt: skip

    async def dont(album: str, *args: Any, **more: Any) -> Any:
        entered.set()  # asked about before it started: it waits for the album's lock now
        return await original["dont"](album, *args, **more)

    async def again(album: str, *args: Any, **more: Any) -> Any:
        if wait == "check_again":
            entered.set()
        return await original["again"](album, *args, **more)

    async def match_group(*args: Any, **more: Any) -> Any:
        if wait == "check_again before recording":  # matched now: the catalog is asked
            entered.set()
            await anyio.to_thread.run_sync(go.wait)
        return await original["group"](*args, **more)

    fills.dont_complete, fills.check_again, fills._match_group = dont, again, match_group  # type: ignore[method-assign]
    lock = LockHeld(w, ident) if wait != "check_again before recording" else None
    try:
        with ThreadPoolExecutor(1) as pool:
            call = tool_later(
                pool, world, token, "change_album_completion", album_id=ident, action=action,
                idempotency_key=f"wait-{how}-{wait}".replace(" ", "-"),
            )  # fmt: skip
            try:
                assert entered.wait(60), "the action did not start"
                end_access(world, how, name)
            finally:
                go.set()
                if lock is not None:
                    lock.free()
            answer = call.result(90)
        if action == "check_again":
            job = wait_for_result(w, WAITING)
            assert job.ok is False and NOT_ADMIN in job.message, job
        assert match_row(w, ident) == before  # nothing recorded
        # The call itself ends refused: by then the agent may not even read its result.
        assert answer["status"] == 401 or answer["ok"] is False, answer
        assert "is left with its own songs" not in str(answer)
    finally:
        go.set()
        fills.dont_complete, fills.check_again, fills._match_group = (  # type: ignore[method-assign]
            original["dont"],
            original["again"],
            original["group"],
        )
        set_admin(world, DEPUTY[0], True)
        forget(w, WAITING)


def test_one_key_stands_for_one_action_also_for_calls_at_the_same_time(world: World) -> None:
    w, _, _ = world
    token = connect(world, (ADMIN_USER, ADMIN_PASSWORD), "admin", "Racing")["access_token"]
    fills = w.services.fills
    assert fills is not None
    first = seed(w, RACED, "deferred", "1 owned, of 9: shown complete")
    other = seed(w, RACED_OTHER, "deferred", "1 owned, of 9: shown complete")
    dont = fills.dont_complete
    entered = threading.Event()
    decided: list[str] = []

    async def counted(album: str, *args: Any, **more: Any) -> Any:
        decided.append(album)
        entered.set()
        return await dont(album, *args, **more)

    fills.dont_complete = counted  # type: ignore[method-assign]
    lock = LockHeld(w, first)
    asked = {"action": "dont_complete", "idempotency_key": "one-key-two-calls"}
    try:
        with ThreadPoolExecutor(3) as pool:
            under_way = tool_later(
                pool, world, token, "change_album_completion", album_id=first, **asked
            )
            try:
                assert entered.wait(60), "the first call did not start"
                # Other input under the key while the first call is under way: refused,
                # and that album is left alone.
                refused = tool(world, token, "change_album_completion", album_id=other, **asked)
                assert refused["ok"] is False and refused["error"]["code"] == "conflict"
                # The same input joins the first call: it starts nothing of its own.
                joined = tool_later(
                    pool, world, token, "change_album_completion", album_id=first, **asked
                )
                time.sleep(1.0)
                assert not joined.done()
            finally:
                lock.free()
            done, same = under_way.result(60), joined.result(60)
    finally:
        fills.dont_complete = dont  # type: ignore[method-assign]
    try:
        assert done["ok"] and done["result"]["state"] == "finished" and "replayed" not in done
        assert same["ok"] and same["replayed"] is True and same["result"] == done["result"]
        assert decided == [first]
        assert outcome(w, RACED) == "kept" and outcome(w, RACED_OTHER) == "deferred"
    finally:
        forget(w, RACED, RACED_OTHER)


def test_a_key_keeps_its_own_result_for_an_hour_and_until_a_restart(world: World) -> None:
    w, _, _ = world
    token = connect(world, (ADMIN_USER, ADMIN_PASSWORD), "admin", "Replaying")["access_token"]
    ident = album_id(w, REPLAYED.title)
    wrong = {"album_id": ident, "action": "change_edition", "release": "demo:999999999",
             "idempotency_key": "replayed-refusal"}  # fmt: skip
    again = {"album_id": ident, "action": "check_again", "idempotency_key": "replayed-check"}
    refused = tool(world, token, "change_album_completion", **wrong)
    assert refused["result"]["state"] == "refused"
    assert "Change edition is for completed albums." in refused["result"]["message"]
    tool(world, token, "change_album_completion", **again)
    checked = settled(world, token, ident)["last_action"]
    assert "is not completed: found only on other albums" in checked["message"]
    # Each key answers with what its own call did, not with the album's latest action.
    replay = tool(world, token, "change_album_completion", **wrong)
    assert replay["replayed"] is True and replay["result"] == refused["result"]
    replay = tool(world, token, "change_album_completion", **again)
    assert replay["replayed"] is True and replay["result"] == checked
    # An uncertain result is settled by reading the album: a check can leave it in its
    # list, so its last action says how it went.
    read = tool(world, token, "get_album_completion", album_id=ident)
    assert read["list"] == "not_completed" and read["last_action"] == checked

    # After an hour the key is forgotten, and so it is by a restart: the call is then a
    # new one (here one that changes nothing).
    asked = w.app.agents.tools.admin._asked
    [key] = [k for k in asked if k[1] == "replayed-refusal"]
    asked[key].at -= 3601
    fresh = tool(world, token, "change_album_completion", **wrong)
    assert "replayed" not in fresh and fresh["result"]["state"] == "refused"
    assert tool(world, token, "change_album_completion", **wrong)["replayed"] is True
    asked.clear()  # (what a restart leaves of them)
    fresh = tool(world, token, "change_album_completion", **wrong)
    assert "replayed" not in fresh and fresh["result"]["state"] == "refused"
    assert outcome(w, REPLAYED) == "none"


def test_an_album_shijhon_has_no_match_for_is_said(world: World) -> None:
    w, _, _ = world
    token = connect(world, (ADMIN_USER, ADMIN_PASSWORD), "admin", "Unknown")["access_token"]
    ident = album_id(w, LOOKED.title)
    forget(w, LOOKED)
    assert tool(world, token, "get_album_completion", album_id=ident)["list"] is None
    answer = tool(
        world, token, "change_album_completion", album_id=ident, action="check_again",
        idempotency_key="no-match-at-all",
    )  # fmt: skip
    assert answer["result"]["state"] == "no_match", answer
    assert match(w, LOOKED) is None
    bad = tool(world, token, "get_album_completion", list="review")
    assert bad.get("ok") is not True

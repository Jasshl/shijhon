"""Navidrome's token epoch at sign-ins: read from its sign-in answer, kept per account, and
older dashboard sessions ended when it rises (a password change)."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import anyio
import pytest

from shijhon.access import AccessDenied, AccessUnavailable, Principal
from shijhon.dashboard.auth import (
    EPOCHS,
    Sessions,
    Superseded,
    recorded_epoch,
    restore_proof,
    signed_in_with,
    token_epoch,
)
from shijhon.dashboard.saved import clear_saved, list_saved
from shijhon.store import Store


def native_token(claims: dict[str, Any] | str, header: str = '{"alg":"HS256"}') -> str:
    """A session token shaped as Navidrome's (its signature is never checked here)."""

    def part(text: str) -> str:
        return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")

    payload = claims if isinstance(claims, str) else json.dumps(claims)
    return f"{part(header)}.{part(payload)}.invented-signature"


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        # Navidrome 0.65.0 leaves the claim out while the epoch is 0 (and a Navidrome
        # without token epochs never has it): 0.
        (native_token({"uid": "owner-id", "sub": "owner"}), 0),
        (native_token({"uid": "owner-id", "sub": "owner", "ep": 3}), 3),
        (native_token({"uid": "owner-id", "ep": 3.0}), 3),
        # The token must name the account Navidrome's answer is for.
        (native_token({"ep": 2}), None),
        (native_token({"sub": "owner", "ep": 2}), None),
        (native_token({"uid": "someone-else", "sub": "owner", "ep": 3}), None),
        (native_token({"uid": "", "ep": 3}), None),
        # Unreadable in any way: no epoch (and no error), however deeply nested.
        pytest.param(native_token("[" * 100_000 + "]" * 100_000), None, id="nested-array"),
        pytest.param(
            native_token('{"uid": "owner-id", "ep": ' + "[" * 50_000 + "]" * 50_000 + "}"),
            None,
            id="nested-epoch",
        ),
        (native_token({"uid": "owner-id", "ep": True}), None),
        (native_token({"uid": "owner-id", "ep": -1}), None),
        (native_token({"uid": "owner-id", "ep": 1.5}), None),
        (native_token({"uid": "owner-id", "ep": "3"}), None),
        (native_token("[1, 2]"), None),
        (native_token("not json"), None),
        ("only.two", None),
        ("a.b.c.d", None),
        ("a.%%%.c", None),
        ("", None),
        (None, None),
        pytest.param("x" * 20_000, None, id="oversized"),
    ],
)
def test_token_epoch_is_read_from_navidromes_sign_in_token(token: Any, expected: Any) -> None:
    assert token_epoch(token, "owner-id") == expected


def test_a_higher_epoch_ends_the_accounts_older_sessions(tmp_path: Path) -> None:
    """Nothing is ended until an earlier epoch is known (sessions from before stay), nor at
    a sign-in with the same epoch, an unknown one or a lower one; a higher one ends all
    the account's dashboard sessions, and nobody else's."""

    async def run() -> None:
        store = await Store.open(tmp_path / "state")
        sessions = Sessions(store)

        async def sign_in(epoch: int | None) -> bool:
            async with store.transaction() as db:
                return await signed_in_with(db, "owner-id", epoch)

        async def kept() -> int | None:
            row = await store.fetchone(
                "SELECT value FROM saved_settings WHERE section=? AND key='owner-id'", [EPOCHS]
            )
            return json.loads(row["value"]) if row else None

        try:
            older, _ = await sessions.create("owner", "owner-id")  # (from before epochs)
            other, _ = await sessions.create("someone", "someone-id")
            assert not await sign_in(None)
            assert await kept() is None
            assert not await sign_in(1)  # no earlier epoch known: nothing ended
            assert await kept() == 1 and await sessions.get(older)
            browser, _ = await sessions.create("owner", "owner-id")
            assert not await sign_in(1)  # the same password
            assert not await sign_in(None)  # (unknown: the kept epoch stays)
            assert await kept() == 1
            assert await sessions.get(older) and await sessions.get(browser)
            assert await sign_in(2)  # the password changed
            assert await kept() == 2
            assert await sessions.get(older) is None and await sessions.get(browser) is None
            assert await sessions.get(other)
            # A lower epoch is a sign-in that a password change overtook: nothing is kept
            # or ended (the whole transaction is undone) ...
            after, _ = await sessions.create("owner", "owner-id")
            with pytest.raises(Superseded):
                await sign_in(1)
            assert await kept() == 2 and await sessions.get(after)
            # ... unless Navidrome was shown to be restored from a backup (it accepts the
            # sign-in's token), while the kept epoch is still the one compared: then it is
            # kept, nothing ended, and the next higher one ends sessions again.
            with pytest.raises(Superseded):
                async with store.transaction() as db:
                    await signed_in_with(db, "owner-id", 1, restored=3)  # (kept: 2)
            async with store.transaction() as db:
                assert not await signed_in_with(db, "owner-id", 1, restored=2)
            assert await kept() == 1 and await sessions.get(after)
            assert await sign_in(2)
            assert await sessions.get(after) is None
        finally:
            await store.close()

    anyio.run(run)


def test_a_sign_in_overtaken_by_a_password_change_makes_no_session(tmp_path: Path) -> None:
    """A sign-in's session is made in the transaction that decides about its epoch: a
    sign-in that a password change overtook (its epoch is lower than the one a later
    sign-in kept) makes none, and ends none."""

    async def run() -> None:
        store = await Store.open(tmp_path / "state")
        sessions = Sessions(store)
        try:
            async with store.transaction() as db:
                await signed_in_with(db, "owner-id", 1)
                newer, _ = await sessions.create("owner", "owner-id", db=db)
            with pytest.raises(Superseded):
                async with store.transaction() as db:
                    await signed_in_with(db, "owner-id", 0)
                    await sessions.create("owner", "owner-id", db=db)
            rows = await store.fetchall("SELECT token_hash FROM dashboard_sessions")
            assert len(rows) == 1 and await sessions.get(newer)
        finally:
            await store.close()

    anyio.run(run)


def test_a_lower_epoch_counts_only_when_navidrome_still_accepts_the_sign_in(
    tmp_path: Path,
) -> None:
    """Before the sign-in's transaction: a lower epoch than the recorded one is checked with
    Navidrome, by reading the account with the session token the sign-in got. Navidrome
    accepts it only while the account's epoch is the token's, so an accepted token shows
    Navidrome went back (a restore from a backup); a refused one, a password change after
    Navidrome checked this sign-in. Nothing is asked when the epoch is not lower."""

    async def run() -> None:
        store = await Store.open(tmp_path / "state")
        access = SimpleNamespace(verify_native=AsyncMock())
        try:
            for epoch in (None, 0, 5):  # (nothing recorded yet)
                assert await restore_proof(store, access, "owner-id", epoch, "t") is None  # type: ignore[arg-type]
            async with store.transaction() as db:
                await signed_in_with(db, "owner-id", 2)
            assert await recorded_epoch(store, "owner-id") == 2
            for epoch in (None, 2, 3):
                assert await restore_proof(store, access, "owner-id", epoch, "t") is None  # type: ignore[arg-type]
            access.verify_native.assert_not_awaited()
            access.verify_native.return_value = Principal("owner-id", "owner", False, frozenset())
            assert await restore_proof(store, access, "owner-id", 1, "restored") == 2  # type: ignore[arg-type]
            access.verify_native.assert_awaited_once_with("restored")
            access.verify_native.return_value = Principal("someone", "owner", False, frozenset())
            with pytest.raises(Superseded):
                await restore_proof(store, access, "owner-id", 1, "t")  # type: ignore[arg-type]
            access.verify_native.side_effect = AccessDenied
            with pytest.raises(Superseded):
                await restore_proof(store, access, "owner-id", 1, "overtaken")  # type: ignore[arg-type]
            access.verify_native.side_effect = AccessUnavailable
            with pytest.raises(AccessUnavailable):
                await restore_proof(store, access, "owner-id", 1, "t")  # type: ignore[arg-type]
        finally:
            await store.close()

    anyio.run(run)


def test_saved_settings_commands_neither_list_nor_clear_sign_in_epochs(tmp_path: Path) -> None:
    """``shijhon saved`` lists and clears settings. The accounts' sign-in epochs are kept
    in the same table but are no setting: they are not shown (account IDs and times), and
    clearing them would let the next sign-in after a password change keep older sessions.
    They stay after an account is deleted in Navidrome, as a number by its ID."""

    async def run() -> None:
        store = await Store.open(tmp_path / "state")
        try:
            async with store.transaction() as db:
                await signed_in_with(db, "owner-id", 4)
            await store.execute(
                "INSERT INTO saved_settings(section,key,value,saved_at,saved_by)"
                " VALUES ('server','log_level','\"info\"',0,'tester')"
            )
        finally:
            await store.close()

    anyio.run(run)
    database = tmp_path / "state"
    listing = list_saved(database)
    assert "server.log_level" in listing
    assert EPOCHS not in listing and "owner-id" not in listing
    assert clear_saved(database, [EPOCHS, f"{EPOCHS}.owner-id", "server"]) == 1

    async def kept() -> int | None:
        store = await Store.open(database)
        try:
            return await recorded_epoch(store, "owner-id")
        finally:
            await store.close()

    assert anyio.run(kept) == 4


def test_ending_sessions_is_undone_with_the_sign_in_that_fails(tmp_path: Path) -> None:
    """The epoch is kept and sessions are ended in the sign-in's own transaction: a sign-in
    whose saving fails ends nothing."""

    async def run() -> None:
        store = await Store.open(tmp_path / "state")
        sessions = Sessions(store)
        try:
            async with store.transaction() as db:
                await signed_in_with(db, "owner-id", 1)
            browser, _ = await sessions.create("owner", "owner-id")
            with pytest.raises(RuntimeError):
                async with store.transaction() as db:
                    assert await signed_in_with(db, "owner-id", 2)
                    raise RuntimeError("the saved sign-in could not be written")
            assert await sessions.get(browser)
        finally:
            await store.close()

    anyio.run(run)

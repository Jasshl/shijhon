"""Bounded private preparation data; no audio links are persisted."""

from __future__ import annotations

import json

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from shijhon.playlists.import_formats import MAX_ROWS

# The longest playlist prepared is as long as a playlist import may be ([playlists]
# import_max_entries, ``Preparation.max_entries``); this is that setting's default.
MAX_ENTRIES = MAX_ROWS
MAX_PLAYLISTS = 1000
MAX_BATCHES = 100
MAX_AGENT_REQUESTS = 1000
ACTIVE = ("waiting", "preparing", "fetching", "verifying")


# Work was about to start or resume, but Downloads no longer hold the authorization that
# Navidrome had just accepted (``Repository.holding``).
CHANGED_MEANWHILE = (
    "Downloads were disconnected or took up another sign-in while this was starting. Try again."
)


class PreparationError(Exception):
    """Fixed messages safe to display; remote error bodies never reach the dashboard."""


class ConnectionRequired(PreparationError):
    """An explicit disconnect: **Connect downloads** connects again with the sign-in."""


class SignInRequired(PreparationError):
    """No working saved sign-in to connect with: Navidrome refused it (a password change)
    or the account forgot it. Only a new sign-in, which Navidrome checks, renews it."""


class Authorization(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    user_id: str = Field(min_length=1, max_length=100)
    username: str = Field(min_length=1, max_length=100)
    token: SecretStr
    salt: SecretStr
    # Navidrome's token epoch at the sign-in this token is from (``Connection.epoch``);
    # None when unknown, as for a copy taken before it was recorded.
    epoch: int | None = Field(default=None, ge=0)

    def stored(self) -> str:
        """As the Downloads row keeps it: a copy saved before the epoch was recorded reads
        back to the same text."""
        data: dict[str, object] = {
            "user_id": self.user_id,
            "username": self.username,
            "token": self.token.get_secret_value(),
            "salt": self.salt.get_secret_value(),
        }
        if self.epoch is not None:
            data["epoch"] = self.epoch
        return json.dumps(data)

    def same_token(self, other: Authorization) -> bool:
        """The same account's same salted token, whatever epoch either records."""
        return (self.user_id, self.username, self.token, self.salt) == (
            other.user_id,
            other.username,
            other.token,
            other.salt,
        )

    def older_than(self, other: Authorization) -> bool:
        """Whether this token is known to be from before a password change that ``other``
        is from: both epochs are known and this one is lower."""
        return self.epoch is not None and other.epoch is not None and self.epoch < other.epoch


def native_id(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 100
        or any(not c.isprintable() for c in value)
        or value.startswith("sh.")
    ):
        raise PreparationError("The playlist contains an invalid native song or playlist ID.")
    return value

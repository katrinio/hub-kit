"""The rules of server-side sessions: the token, its digest and the two time limits.

Standard library only, so it needs no extra. The service keeps the sessions in its own database, in the transactions of
its users; what the storage must hold to is in docs/design-sessions.md.
"""

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal


def new_token() -> str:
    """The value of the cookie: 256 random bits. Never store or log it."""
    return secrets.token_urlsafe(32)


def digest(token: str) -> str:
    """What the service stores and looks a session up by. A fast hash is enough: a random token cannot be guessed."""
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass(frozen=True)
class Policy:
    """How long a session lives. Pass all times in UTC, either all with a time zone or all without."""

    idle: timedelta  # without a request
    absolute: timedelta  # from the sign-in, however active
    touch: timedelta = timedelta(hours=1)  # last_seen_at is written at most this often

    def __post_init__(self) -> None:
        if not timedelta(0) < self.touch < self.idle <= self.absolute:
            raise ValueError("A session policy needs 0 < touch < idle <= absolute")

    def refusal(self, created_at: datetime, last_seen_at: datetime, now: datetime) -> Literal["expired", "idle"] | None:
        """Why the session is over, or None while it is alive."""
        if now >= created_at + self.absolute:
            return "expired"
        if now >= last_seen_at + self.idle:
            return "idle"
        return None

    def stale(self, last_seen_at: datetime, now: datetime) -> bool:
        """Whether it is time to write last_seen_at again."""
        return now >= last_seen_at + self.touch

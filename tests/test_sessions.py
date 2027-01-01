import hashlib
import re
from datetime import UTC, datetime, timedelta

import pytest

from hub_kit.auth import sessions

START = datetime(2027, 1, 1, tzinfo=UTC)
SECOND = timedelta(seconds=1)
POLICY = sessions.Policy(idle=timedelta(days=14), absolute=timedelta(days=30))


def test_tokens_are_random_and_fit_a_cookie() -> None:
    tokens = {sessions.new_token() for _ in range(100)}
    assert len(tokens) == 100
    assert all(re.fullmatch(r"[A-Za-z0-9_-]{43}", token) for token in tokens)


def test_digest_is_sha256_and_takes_any_cookie() -> None:
    # Services store it: another result would sign everyone out.
    assert sessions.digest("token") == hashlib.sha256(b"token").hexdigest()
    assert sessions.digest("") != sessions.digest("é\x00") != sessions.digest("token")


@pytest.mark.parametrize(
    ("seen", "now", "reason"),
    [
        (timedelta(0), timedelta(0), None),
        (timedelta(0), timedelta(days=14) - SECOND, None),
        (timedelta(0), timedelta(days=14), "idle"),
        # A request moves the idle limit, never the absolute one.
        (timedelta(days=13), timedelta(days=27) - SECOND, None),
        (timedelta(days=29), timedelta(days=30) - SECOND, None),
        (timedelta(days=29), timedelta(days=30), "expired"),
        (timedelta(0), timedelta(days=99), "expired"),
    ],
)
def test_limits(seen: timedelta, now: timedelta, reason: str | None) -> None:
    assert POLICY.refusal(START, START + seen, START + now) == reason


def test_times_without_a_zone_work_but_do_not_mix() -> None:
    naive = START.replace(tzinfo=None)
    assert POLICY.refusal(naive, naive, naive) is None
    with pytest.raises(TypeError):
        POLICY.refusal(naive, naive, START)


def test_last_seen_is_written_once_in_a_while() -> None:
    assert not POLICY.stale(START, START + timedelta(hours=1) - SECOND)
    assert POLICY.stale(START, START + timedelta(hours=1))


@pytest.mark.parametrize(
    ("idle", "absolute", "touch"),
    [(0, 30, 0), (14, 30, 0), (14, 30, -1), (14, 30, 14), (30, 14, 1), (-1, 30, 1)],
)
def test_impossible_policy_is_refused(idle: int, absolute: int, touch: int) -> None:
    with pytest.raises(ValueError, match="session policy"):
        sessions.Policy(timedelta(days=idle), timedelta(days=absolute), timedelta(days=touch))

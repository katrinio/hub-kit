import asyncio
import base64
import hashlib
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from hub_kit.auth import google

PROFILE = {"sub": "sub-1", "given_name": "Anna", "name": "Anna K", "email": "a@example.test", "email_verified": True}


def sign_in(
    profile: Any = PROFILE,
    token: Any = {"access_token": "access"},  # noqa: B006
    token_status: int = 200,
    seen: list[httpx.Request] | None = None,
) -> google.GoogleIdentity:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        if str(request.url) == google.TOKEN_URL:
            return httpx.Response(token_status, json=token)
        assert str(request.url) == google.USERINFO_URL
        return httpx.Response(200, json=profile)

    transport = httpx.MockTransport(handler)
    return asyncio.run(google.async_identity("123", "secret", "https://app/cb", "code", "verifier", transport))


def test_identity_and_requests() -> None:
    seen: list[httpx.Request] = []
    assert sign_in(seen=seen) == ("sub-1", "Anna", "a@example.test")

    form = {k: v[0] for k, v in parse_qs(seen[0].content.decode()).items()}
    assert form == {
        "client_id": "123",
        "client_secret": "secret",
        "redirect_uri": "https://app/cb",
        "grant_type": "authorization_code",
        "code": "code",
        "code_verifier": "verifier",
    }
    assert seen[1].headers["authorization"] == "Bearer access"


@pytest.mark.parametrize("verified", [False, None, "true", 1])
def test_unverified_email_is_dropped(verified: object) -> None:
    assert sign_in(PROFILE | {"email_verified": verified}).email is None


def test_name_falls_back_to_full_name_then_to_none() -> None:
    assert sign_in(PROFILE | {"given_name": " "}).name == "Anna K"
    assert sign_in({"sub": "sub-1"}) == ("sub-1", None, None)


@pytest.mark.parametrize("profile", [{}, {"sub": " "}, {"sub": 42}, {"sub": "x" * 256}, []])
def test_unacceptable_profile_is_refused(profile: object) -> None:
    with pytest.raises(google.GoogleIdentityError):
        sign_in(profile)


@pytest.mark.parametrize("token", [{}, {"access_token": ""}, {"access_token": 1}, []])
def test_missing_access_token_is_refused(token: object) -> None:
    with pytest.raises(google.GoogleIdentityError):
        sign_in(token=token)


@pytest.mark.parametrize("body", [{"error": "invalid_grant"}, []])
def test_refused_code_raises_http_error(body: object, caplog: pytest.LogCaptureFixture) -> None:
    with pytest.raises(httpx.HTTPStatusError):
        sign_in(token=body, token_status=400)
    assert "secret" not in caplog.text


def test_authorization_url_uses_s256_challenge_of_verifier() -> None:
    url = google.authorization_url("123", "https://app/cb", "st", "verifier")

    parts = urlsplit(url)
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    expected = base64.urlsafe_b64encode(hashlib.sha256(b"verifier").digest()).rstrip(b"=").decode()
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == google.AUTHORIZATION_URL
    assert query == {
        "client_id": "123",
        "redirect_uri": "https://app/cb",
        "response_type": "code",
        "scope": "openid profile email",
        "state": "st",
        "code_challenge": expected,
        "code_challenge_method": "S256",
        "prompt": "select_account",
    }

import asyncio
import base64
import hashlib
import json
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from hub_kit.auth import telegram

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
JWKS = {"keys": [{**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key())), "kid": "k1"}]}


def signed_token(key: Any = KEY, kid: str = "k1", **claims: Any) -> str:
    now = int(time.time())
    payload = {"iss": telegram.ISSUER, "aud": "123", "sub": "sub-1", "id": 42, "iat": now, "exp": now + 60}
    payload |= {"nonce": "n"} | claims
    return jwt.encode({k: v for k, v in payload.items() if v is not None}, key, algorithm="RS256", headers={"kid": kid})


def telegram_api(id_token: str, seen: list[httpx.Request] | None = None) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        if request.url.path == "/token":
            return httpx.Response(200, json={"id_token": id_token})
        return httpx.Response(200, json=JWKS)

    return httpx.MockTransport(handler)


def sign_in(id_token: str, seen: list[httpx.Request] | None = None) -> dict[str, Any]:
    return telegram.identity("123", "secret", "https://app/cb", "code", "verifier", "n", telegram_api(id_token, seen))


def test_valid_token_gives_numeric_id() -> None:
    assert sign_in(signed_token(id="42"))["id"] == 42
    assert sign_in(signed_token(id=42))["sub"] == "sub-1"


def test_token_request_carries_client_credentials_and_verifier() -> None:
    seen: list[httpx.Request] = []
    sign_in(signed_token(), seen)

    token_request = seen[0]
    assert token_request.headers["authorization"] == "Basic " + base64.b64encode(b"123:secret").decode()
    form = parse_qs(token_request.content.decode())
    assert form["code"] == ["code"]
    assert form["code_verifier"] == ["verifier"]
    assert form["redirect_uri"] == ["https://app/cb"]


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(signed_token(OTHER_KEY), id="other key"),
        pytest.param(signed_token(kid="k2"), id="unknown kid"),
        pytest.param(signed_token(aud="999"), id="audience"),
        pytest.param(signed_token(iss="https://evil.test"), id="issuer"),
        pytest.param(signed_token(nonce="replayed"), id="nonce"),
        pytest.param(signed_token(nonce=None), id="no nonce"),
        pytest.param(signed_token(exp=int(time.time()) - 600), id="expired"),
        pytest.param(signed_token(sub=" "), id="blank sub"),
        pytest.param(signed_token(id="-1"), id="negative id"),
        pytest.param(signed_token(id="1" * 20), id="too long id"),
        pytest.param(signed_token(id=True), id="bool id"),
        pytest.param(signed_token(id=None), id="no id"),
    ],
)
def test_forged_or_foreign_tokens_are_refused(token: str) -> None:
    with pytest.raises((telegram.TelegramIdentityError, jwt.PyJWTError)):
        sign_in(token)


def test_unsigned_token_is_refused() -> None:
    now = int(time.time())
    claims = {"iss": telegram.ISSUER, "aud": "123", "sub": "s", "id": 42, "iat": now, "exp": now + 60, "nonce": "n"}
    token = jwt.encode(claims, key=None, algorithm="none", headers={"kid": "k1"})
    with pytest.raises(jwt.PyJWTError):
        sign_in(token)


def test_missing_id_token_is_refused() -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"access_token": "x"}))
    with pytest.raises(telegram.TelegramIdentityError):
        telegram.identity("123", "secret", "cb", "code", "v", "n", transport)


def test_refused_code_raises_http_error() -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(400, json={"error": "invalid_grant"}))
    with pytest.raises(httpx.HTTPStatusError):
        telegram.identity("123", "secret", "cb", "code", "v", "n", transport)


def test_async_identity_matches_blocking_version() -> None:
    claims = asyncio.run(
        telegram.async_identity("123", "secret", "cb", "code", "v", "n", telegram_api(signed_token(id="7")))
    )
    assert claims["id"] == 7


def test_authorization_url_uses_s256_challenge_of_verifier() -> None:
    url = telegram.authorization_url("123", "https://app/cb", "st", "no", "verifier")

    parts = urlsplit(url)
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    expected = base64.urlsafe_b64encode(hashlib.sha256(b"verifier").digest()).rstrip(b"=").decode()
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == f"{telegram.ISSUER}/auth"
    assert query == {
        "client_id": "123",
        "redirect_uri": "https://app/cb",
        "response_type": "code",
        "scope": "openid profile",
        "state": "st",
        "nonce": "no",
        "code_challenge": expected,
        "code_challenge_method": "S256",
    }


def test_login_secrets_are_fresh_and_distinct() -> None:
    first, second = telegram.login_secrets(), telegram.login_secrets()
    assert len(set(first + second)) == 6

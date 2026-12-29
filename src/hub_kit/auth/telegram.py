"""Telegram sign-in: the OpenID Connect authorization code flow with PKCE.

Needs the ``telegram`` extra (``hub-kit[telegram]``). Typical use in a web app:

1. ``state, nonce, verifier = login_secrets()``; keep them in a short-lived cookie.
2. Redirect to ``authorization_url(...)``.
3. In the callback, compare ``state`` and call ``identity(...)`` or ``await async_identity(...)``.

``identity`` and ``async_identity`` raise ``httpx.HTTPError`` when Telegram cannot be reached or refuses
the code, ``jwt.PyJWTError`` when the ID token's signature or standard claims are wrong, and
``TelegramIdentityError`` for everything else that makes the identity unacceptable.
"""

import base64
import hashlib
import secrets
from typing import Any
from urllib.parse import urlencode

import httpx
import jwt

ISSUER = "https://oauth.telegram.org"
TOKEN_URL = f"{ISSUER}/token"
JWKS_URL = f"{ISSUER}/.well-known/jwks.json"
TIMEOUT_SECONDS = 10


class TelegramIdentityError(ValueError):
    """The ID token does not carry an acceptable Telegram identity."""


def login_secrets() -> tuple[str, str, str]:
    """Fresh ``state``, ``nonce`` and PKCE ``verifier`` for one sign-in attempt."""
    return secrets.token_urlsafe(32), secrets.token_urlsafe(32), secrets.token_urlsafe(32)


def authorization_url(client_id: str, redirect_uri: str, state: str, nonce: str, verifier: str) -> str:
    """The Telegram page that asks the user to sign in."""
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "openid profile",
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge.decode(),
        "code_challenge_method": "S256",
    }
    return f"{ISSUER}/auth?{urlencode(params)}"


def verify_id_token(id_token: str, jwks: dict[str, Any], client_id: str, nonce: str) -> dict[str, Any]:
    """Check an ID token against Telegram's signing keys and return its claims.

    ``claims["id"]`` is always the numeric Telegram user ID.
    """
    kid = jwt.get_unverified_header(id_token).get("kid")
    keys = jwks.get("keys")
    if not isinstance(keys, list):
        keys = []
    key = next((k for k in keys if isinstance(k, dict) and k.get("kid") == kid), None)
    if key is None:
        raise TelegramIdentityError("Telegram signing key not found")
    claims: dict[str, Any] = jwt.decode(
        id_token,
        jwt.PyJWK.from_dict(key, algorithm="RS256").key,
        algorithms=["RS256"],
        options={"require": ["exp", "iat", "sub"]},
        audience=client_id,
        issuer=ISSUER,
    )
    if "nonce" not in claims:
        raise TelegramIdentityError("Telegram nonce missing")
    if claims["nonce"] != nonce:
        raise TelegramIdentityError("Telegram nonce mismatch")
    if not isinstance(claims.get("sub"), str) or not claims["sub"].strip():
        raise TelegramIdentityError("Invalid Telegram identity")
    claims["id"] = _telegram_id(claims.get("id"))
    return claims


def identity(
    client_id: str,
    client_secret: str,
    redirect_uri: str,
    code: str,
    verifier: str,
    nonce: str,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Exchange the callback ``code`` for verified claims (blocking version)."""
    with httpx.Client(timeout=TIMEOUT_SECONDS, transport=transport) as client:
        request = _token_request(client_id, client_secret, redirect_uri, code, verifier)
        id_token = _id_token(client.post(TOKEN_URL, **request))
        jwks = _jwks(client.get(JWKS_URL))
    return verify_id_token(id_token, jwks, client_id, nonce)


async def async_identity(
    client_id: str,
    client_secret: str,
    redirect_uri: str,
    code: str,
    verifier: str,
    nonce: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Exchange the callback ``code`` for verified claims."""
    async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS, transport=transport) as client:
        request = _token_request(client_id, client_secret, redirect_uri, code, verifier)
        id_token = _id_token(await client.post(TOKEN_URL, **request))
        jwks = _jwks(await client.get(JWKS_URL))
    return verify_id_token(id_token, jwks, client_id, nonce)


def _token_request(client_id: str, client_secret: str, redirect_uri: str, code: str, verifier: str) -> dict[str, Any]:
    return {
        "auth": (client_id, client_secret),
        "data": {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": verifier,
        },
    }


def _id_token(response: httpx.Response) -> str:
    response.raise_for_status()
    body = response.json()
    id_token = body.get("id_token") if isinstance(body, dict) else None
    if not isinstance(id_token, str) or not id_token:
        raise TelegramIdentityError("Invalid Telegram ID token")
    return id_token


def _jwks(response: httpx.Response) -> dict[str, Any]:
    response.raise_for_status()
    body = response.json()
    if not isinstance(body, dict):
        raise TelegramIdentityError("Invalid Telegram signing keys")
    return body


def _telegram_id(value: object) -> int:
    # Telegram may send the ID as a decimal string; 19 digits is the most a 64-bit ID can have.
    if isinstance(value, str) and len(value) <= 19 and value.isascii() and value.isdecimal():
        value = int(value)
    if type(value) is not int or not 0 < value < 2**63:
        raise TelegramIdentityError("Invalid Telegram user ID")
    return value

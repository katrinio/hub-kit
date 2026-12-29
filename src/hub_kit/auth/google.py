"""Google sign-in: the OAuth authorization code flow with PKCE.

Needs the ``google`` extra (``hub-kit[google]``). Typical use in a web app:

1. Make a random ``state`` and ``verifier``; keep them in a short-lived cookie.
2. Redirect to ``authorization_url(...)``.
3. In the callback, compare ``state`` and call ``await async_identity(...)``.

``async_identity`` raises ``httpx.HTTPError`` when Google cannot be reached or refuses the code, and
``GoogleIdentityError`` when its answer does not carry an acceptable identity.
"""

import base64
import hashlib
import logging
from typing import Any, NamedTuple
from urllib.parse import urlencode

import httpx

AUTHORIZATION_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
TIMEOUT_SECONDS = 10

logger = logging.getLogger(__name__)


class GoogleIdentityError(ValueError):
    """Google's answer does not carry an acceptable identity."""


class GoogleIdentity(NamedTuple):
    """Who signed in. Recognise people by ``sub``: a name or an email can change."""

    sub: str
    name: str | None
    email: str | None  # only an address Google has verified


def authorization_url(client_id: str, redirect_uri: str, state: str, verifier: str) -> str:
    """The Google page that asks the user to choose an account."""
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "openid profile email",
        "state": state,
        "code_challenge": challenge.decode(),
        "code_challenge_method": "S256",
        "prompt": "select_account",
    }
    return f"{AUTHORIZATION_URL}?{urlencode(params)}"


async def async_identity(
    client_id: str,
    client_secret: str,
    redirect_uri: str,
    code: str,
    verifier: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> GoogleIdentity:
    """Exchange the callback ``code`` for the identity of the user."""
    async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS, transport=transport) as client:
        token = await client.post(
            TOKEN_URL,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": verifier,
            },
        )
        if token.is_error:
            logger.warning("Google token exchange rejected: status=%d error=%s", token.status_code, _error(token))
            token.raise_for_status()
        access_token = _body(token).get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise GoogleIdentityError("Invalid Google access token")
        # The profile comes straight from Google over TLS, so there is no ID token to verify.
        response = await client.get(USERINFO_URL, headers={"Authorization": f"Bearer {access_token}"})
        response.raise_for_status()
        profile = _body(response)

    sub = profile.get("sub")
    if not isinstance(sub, str) or not sub.strip() or len(sub) > 255:
        raise GoogleIdentityError("Invalid Google subject")
    email = _text(profile.get("email")) if profile.get("email_verified") is True else None
    return GoogleIdentity(sub, _text(profile.get("given_name")) or _text(profile.get("name")), email)


def _body(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError as error:
        raise GoogleIdentityError("Invalid Google response") from error
    if not isinstance(body, dict):
        raise GoogleIdentityError("Invalid Google response")
    return body


def _error(response: httpx.Response) -> object:
    try:
        return _body(response).get("error", "unknown")
    except GoogleIdentityError:
        return "unknown"


def _text(value: object) -> str | None:
    return (value.strip() or None) if isinstance(value, str) else None

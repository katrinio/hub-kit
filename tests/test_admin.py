import asyncio
from collections.abc import Callable
from dataclasses import asdict, replace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from hub_kit import admin

TOKEN = {"Authorization": "Bearer secret"}
ANNA = admin.User("a1", "Anna", None, 42, None, "2026-01-01T00:00:00Z", None, None)


class Store:
    def __init__(self) -> None:
        self.mode = "invite"
        self.users = {"a1": ANNA}

    def set_mode(self, mode: str) -> None:
        self.mode = mode

    def change(self, user_id: str, **fields: Any) -> admin.User | None:
        if user_id in self.users:
            self.users[user_id] = replace(self.users[user_id], **fields)
        return self.users.get(user_id)


def as_async(function: Callable[..., Any]) -> Callable[..., Any]:
    async def call(*args: Any) -> Any:
        return function(*args)

    return call


def make_app(
    token: str = "secret",
    wrap: Callable[..., Any] = lambda f: f,
    public_url: Any = "https://app",
    **changes: Any,
) -> FastAPI:
    store = Store()
    backend = admin.Backend(
        registration=wrap(lambda: store.mode),
        set_registration=wrap(store.set_mode),
        issue_invitation=wrap(lambda: ("code", "2026-01-02T00:00:00Z")),
        users=wrap(store.users.values),
        approve=wrap(lambda user_id: store.change(user_id, approved_at="now")),
        disable=wrap(lambda user_id: store.change(user_id, disabled_at="now")),
        enable=wrap(lambda user_id: store.change(user_id, disabled_at=None)),
    )
    app = FastAPI()
    app.include_router(admin.create_router(token, replace(backend, **changes), public_url))
    return app


def call(app: FastAPI, method: str, path: str, headers: dict[str, str] = TOKEN, **kwargs: Any) -> httpx.Response:
    async def send() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="https://host.test") as client:
            return await client.request(method, "/admin-api" + path, headers=headers, **kwargs)

    return asyncio.run(send())


ROUTES = [
    ("GET", "/settings"),
    ("PUT", "/settings"),
    ("POST", "/invitations"),
    ("GET", "/users"),
    ("POST", "/users/a1/approve"),
]


@pytest.mark.parametrize(("method", "path"), ROUTES)
def test_every_route_needs_the_token(method: str, path: str) -> None:
    body = {"json": {"registration": "open"}}
    for headers in ({}, {"Authorization": "Bearer no"}, {"Authorization": "secret"}, {"Authorization": "Bearer "}):
        assert call(make_app(), method, path, headers, **body).status_code == 401
        assert call(make_app(token=""), method, path, headers, **body).status_code == 404
    assert call(make_app(), method, path, **body).status_code == 200


@pytest.mark.parametrize("wrap", [lambda f: f, as_async], ids=["plain", "async"])
def test_contract(wrap: Callable[..., Any]) -> None:
    app = make_app(wrap=wrap)

    assert call(app, "GET", "/settings").json() == {"registration": "invite"}
    assert call(app, "PUT", "/settings", json={"registration": "closed"}).json() == {"registration": "closed"}
    assert call(app, "GET", "/settings").json() == {"registration": "closed"}

    invitation = {"url": "https://app/invite/code", "expires_at": "2026-01-02T00:00:00Z"}
    assert call(app, "POST", "/invitations").json() == invitation

    assert call(app, "GET", "/users").json() == [asdict(ANNA)]
    assert call(app, "POST", "/users/a1/approve").json() == asdict(ANNA) | {"approved_at": "now"}
    assert call(app, "POST", "/users/a1/disable").json()["disabled_at"] == "now"
    assert call(app, "POST", "/users/a1/enable").json()["disabled_at"] is None


def test_wrong_requests_are_refused() -> None:
    app = make_app()
    assert call(app, "PUT", "/settings", json={"registration": "public"}).status_code == 422
    assert call(app, "POST", "/users/missing/approve").status_code == 404
    assert call(app, "POST", "/users/a1/delete").status_code == 422


def test_invitation_link_can_follow_the_request() -> None:
    app = make_app(public_url=lambda request: f"https://{request.headers['host']}")
    assert call(app, "POST", "/invitations").json()["url"] == "https://host.test/invite/code"


@pytest.mark.parametrize("wrap", [lambda f: f, as_async], ids=["plain", "async"])
@pytest.mark.parametrize("enabled", [True, False])
def test_analytics_is_reported_only_by_a_service_that_has_it(wrap: Callable[..., Any], enabled: bool) -> None:
    assert call(make_app(), "GET", "/settings").json() == {"registration": "invite"}
    assert call(make_app(), "GET", "/users").json()[0]["analytics"] is None

    users = [replace(ANNA, analytics=status) for status in ("on", "off", "ask", "excluded")]
    app = make_app(wrap=wrap, users=wrap(lambda: users), analytics_enabled=wrap(lambda: enabled))
    assert call(app, "GET", "/settings").json() == {"registration": "invite", "analytics_enabled": enabled}
    assert [user["analytics"] for user in call(app, "GET", "/users").json()] == ["on", "off", "ask", "excluded"]

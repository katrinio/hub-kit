"""The admin API that cockpit calls: registration mode, invitations and users.

Needs the ``admin`` extra (``hub-kit[admin]``). The paths and the JSON are the contract with cockpit, the
same in every service; the service brings a ``Backend`` that works with its own database.

The bearer token is the only protection here, so the web server must also keep /admin-api/ off the internet.
"""

import hmac
import inspect
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

Mode = Literal["open", "invite", "closed"]
Analytics = Literal["on", "off", "ask", "excluded"]


@dataclass(frozen=True)
class User:
    """A user as cockpit sees them. Times are ISO 8601 strings."""

    id: int | str
    name: str
    username: str | None
    telegram_id: int | None
    email: str | None
    created_at: str | None
    approved_at: str | None
    disabled_at: str | None
    # The answer to the analytics question; ask: not answered yet. None: the service does not report it.
    analytics: Analytics | None = None


@dataclass(frozen=True)
class Backend:
    """What a service does with its own database. Each function may be plain or async; plain ones run in a thread."""

    registration: Callable[[], str | Awaitable[str]]
    set_registration: Callable[[Mode], None | Awaitable[None]]
    # A new one-time code and its expiry time.
    issue_invitation: Callable[[], tuple[str, str] | Awaitable[tuple[str, str]]]
    users: Callable[[], Iterable[User] | Awaitable[Iterable[User]]]
    # These take the ID from the URL and return the changed user, or None if there is no such user.
    approve: Callable[[str], User | None | Awaitable[User | None]]
    disable: Callable[[str], User | None | Awaitable[User | None]]
    enable: Callable[[str], User | None | Awaitable[User | None]]
    # Whether the service collects analytics at all. Without it GET /settings does not mention analytics.
    analytics_enabled: Callable[[], bool | Awaitable[bool]] | None = None


class Registration(BaseModel):
    registration: Mode


def create_router(token: str, backend: Backend, public_url: str | Callable[[Request], str]) -> APIRouter:
    """The /admin-api routes. With an empty token every route answers 404.

    ``public_url`` is the start of invitation links, without a slash at the end.
    """

    def authorize(request: Request) -> None:
        if not token:
            raise HTTPException(404)
        given = request.headers.get("authorization", "").encode()
        if not hmac.compare_digest(given, f"Bearer {token}".encode()):
            raise HTTPException(401)

    router = APIRouter(prefix="/admin-api", dependencies=[Depends(authorize)], include_in_schema=False)

    @router.get("/settings")
    async def read_settings() -> dict[str, str | bool]:
        settings = {"registration": await _run(backend.registration)}
        if backend.analytics_enabled:
            settings["analytics_enabled"] = await _run(backend.analytics_enabled)
        return settings

    @router.put("/settings")
    async def write_settings(body: Registration) -> Registration:
        await _run(backend.set_registration, body.registration)
        return body

    @router.post("/invitations")
    async def new_invitation(request: Request) -> dict[str, str]:
        code, expires_at = await _run(backend.issue_invitation)
        origin = public_url if isinstance(public_url, str) else public_url(request)
        return {"url": f"{origin}/invite/{code}", "expires_at": expires_at}

    @router.get("/users")
    async def list_users() -> list[User]:
        return list(await _run(backend.users))

    @router.post("/users/{user_id}/{action}")
    async def change(user_id: str, action: Literal["approve", "disable", "enable"]) -> User:
        actions = {"approve": backend.approve, "disable": backend.disable, "enable": backend.enable}
        user: User | None = await _run(actions[action], user_id)
        if user is None:
            raise HTTPException(404, "User not found")
        return user

    return router


async def _run(function: Callable[..., Any], *args: Any) -> Any:
    # Calling an async function in the thread only creates its coroutine; it is awaited here, on the event loop.
    result = await run_in_threadpool(function, *args)
    return await result if inspect.isawaitable(result) else result

# ruff: noqa: RUF001 - Cyrillic texts are test data
import asyncio
import contextlib
import errno
import inspect
import io
import json
import logging
import os
import re
import signal
import socket
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any, NamedTuple

import httpx
import pytest
from fastapi import APIRouter, FastAPI
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

from hub_kit import logs

TOKEN = "s3cret-value-1"
BOT_TOKEN = "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawx"
LOGGERS = ("", "uvicorn", "uvicorn.error", "uvicorn.access", "httpx", "httpcore", "urllib3", "aiosqlite")

log = logging.getLogger("app.module")
lock_pipe = pytest.mark.skipif(sys.platform != "linux", reason="only Linux can lock a pipe")


@pytest.fixture(autouse=True)
def restore_logging() -> Iterator[None]:
    loggers = [logging.getLogger(name) for name in LOGGERS]
    before = [(item.handlers[:], item.level, item.propagate, item.disabled) for item in loggers]
    hooks = sys.excepthook, threading.excepthook
    yield
    for item, (handlers, level, propagate, disabled) in zip(loggers, before, strict=True):
        item.handlers[:], item.propagate, item.disabled = handlers, propagate, disabled
        item.setLevel(level)
    sys.excepthook, threading.excepthook = hooks


class Lines:
    """What the service has written to stdout."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch, self.stream = monkeypatch, io.StringIO()

    def setup(self, version: str = "0.9.0", **options: Any) -> None:
        # Not capsys: pytest puts its own stdout and log handlers back between fixtures and the test.
        self.monkeypatch.setattr(sys, "stdout", self.stream)
        logs.setup("roll", version, **options)

    def __call__(self) -> list[dict[str, Any]]:
        """The records since the last call, one JSON object per line."""
        text = self.stream.getvalue()
        self.stream.seek(0)
        self.stream.truncate()
        return [json.loads(line, parse_constant=pytest.fail) for line in text.split("\n")[:-1]]


@pytest.fixture
def lines(monkeypatch: pytest.MonkeyPatch) -> Lines:
    monkeypatch.delenv("LOG_LEVEL", raising=False)
    monkeypatch.setenv("APP_TOKEN", TOKEN)
    lines = Lines(monkeypatch)
    lines.setup()
    return lines


def raise_error(error: BaseException) -> None:
    raise error


# Format


def test_record_has_the_required_fields(lines: Lines) -> None:
    log.info("Import finished", extra={"rolls": 3, "dry_run": False})
    (record,) = lines()
    timestamp = record.pop("timestamp")
    assert len(timestamp) == len("2026-01-01T00:00:00.000Z")
    assert timestamp.endswith("Z")
    assert record == {
        "level": "INFO",
        "service": "roll",
        "version": "0.9.0",
        "component": "app.module",
        "message": "Import finished",
        "rolls": 3,
        "dry_run": False,
    }


def test_unicode_and_newlines_stay_in_one_line(capsys: pytest.CaptureFixture[str]) -> None:
    logs.setup("roll", "1")
    log.info("Плёнка 🎞\nвторая\r\nстрока")
    output = capsys.readouterr().out
    assert output.count("\n") == 1
    assert "Плёнка 🎞" in output
    assert json.loads(output)["message"] == "Плёнка 🎞\nвторая\r\nстрока"


def test_undecodable_file_name(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    with (tmp_path / "out").open("w", encoding="utf-8") as stream:
        monkeypatch.setattr(sys, "stdout", stream)
        logs.setup("roll", "1")
        log.info("file %s", "\udc80.jpg")
    assert json.loads((tmp_path / "out").read_bytes())["message"] == "file \udc80.jpg"


def test_exception_and_its_cause(lines: Lines) -> None:
    try:
        try:
            raise_error(OSError(f"cannot open {TOKEN}"))
        except OSError as error:
            raise ValueError("sheet failed") from error
    except ValueError:
        log.exception("Contact sheet failed")
    (record,) = lines()
    assert (record["level"], record["error_type"]) == ("ERROR", "ValueError")
    assert "OSError: cannot open ***" in record["stack"]
    assert record["stack"].endswith("ValueError: sheet failed")


def test_stack_info(lines: Lines) -> None:
    log.info("here", stack_info=True)
    (record,) = lines()
    assert "test_stack_info" in record["stack"]
    assert "error_type" not in record


def test_long_text_is_cut_after_masking(lines: Lines) -> None:
    log.info("%s", "a" * 1990 + TOKEN + "b" * 20_000)
    (record,) = lines()
    assert len(record["message"]) < logs.MAX_TEXT + 10
    assert "s3cret" not in record["message"]


# Fields that JSON cannot hold


class Broken:
    def __str__(self) -> str:
        raise RuntimeError(TOKEN)


class Changing(dict[str, Any]):
    def items(self) -> Any:
        raise RuntimeError("dictionary changed size during iteration")


def test_values_json_cannot_hold(lines: Lines) -> None:
    loop: list[Any] = []
    loop.append(loop)
    log.info(
        "odd",
        extra={
            "path": Path("/data"),
            "nan": float("nan"),
            "broken": Broken(),
            "loop": loop,
            "changing": Changing(),
            "keys": 1,
            "map": {1: {2}, None: b"x"},
            "huge": 10**5000,
        },
    )
    (record,) = lines()
    assert record["path"] == "/data"
    assert record["nan"] == "nan"
    assert record["broken"] == "<unprintable Broken>"
    assert record["changing"] == "<unprintable Changing>"
    assert "<too deep>" in json.dumps(record["loop"])
    assert record["map"] == {"1": [2], "None": "b'x'"}
    assert record["huge"] == "<unprintable int>"


def test_extra_cannot_replace_required_fields(lines: Lines) -> None:
    names = ("timestamp", "level", "service", "version", "component", "request_id", "error_type", "stack")
    log.info("conflict", extra=dict.fromkeys(names, "mine"))
    (record,) = lines()
    assert (record["service"], record["level"], record["component"]) == ("roll", "INFO", "app.module")
    assert all(record[f"extra_{name}"] == "mine" for name in names)
    assert not {"request_id", "error_type", "stack"} & record.keys()


@pytest.mark.parametrize(
    ("message", "args"), [("%d files", (TOKEN,)), ("%s", (1, TOKEN)), ("%(a)s", ({"b": TOKEN},)), ("%s", (Broken(),))]
)
def test_wrong_arguments_neither_lose_nor_leak(lines: Lines, message: str, args: tuple[Any, ...]) -> None:
    lines.setup()  # without the handler of pytest, which fails on such arguments
    log.info(message, *args)
    (record,) = lines()
    assert record["message"].startswith(message)
    assert TOKEN not in record["message"]


def test_failed_write_does_not_print_the_record(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    logs.setup("roll", "1")
    monkeypatch.setattr(logging.getLogger().handlers[0], "stream", None)
    log.info("private %s", TOKEN)
    assert capsys.readouterr().err == "Log record from app.module lost: AttributeError\n"


# Limits

REQUIRED = {"timestamp", "level", "service", "version", "component", "message"}


def size(record: dict[str, Any]) -> int:
    return len(json.dumps(record, ensure_ascii=False).encode("utf-8", "backslashreplace")) + 1


@pytest.mark.parametrize("character", ["a", "ы", "🎞", "\x01", '"', "\udc80"])
def test_record_size_is_limited_in_bytes(lines: Lines, character: str) -> None:
    text = character * 20_000
    token = logs.request_id.set(text)
    try:
        raise_error(type(text[:300].replace("\udc80", "x"), (Exception,), {})(text))
    except Exception:
        logging.getLogger(text).exception("%s", text, extra={"big": text, "small": 1, "list": [text] * 50})
    finally:
        logs.request_id.reset(token)
    (record,) = lines()
    assert size(record) <= logs.MAX_RECORD
    assert record["truncated"] is True
    assert record.keys() >= REQUIRED | {"request_id", "error_type", "stack", "small"}
    assert (record["service"], record["level"]) == ("roll", "ERROR")
    assert record["stack"].startswith("Traceback")


def test_only_the_extra_fields_that_do_not_fit_are_dropped(lines: Lines) -> None:
    log.info("many", extra={"first": 1, "big": ["x" * 7000] * 5, "last": 2, "truncated": "mine"})
    (record,) = lines()
    assert (record["message"], record["first"], record["last"]) == ("many", 1, 2)
    assert (record["truncated"], record["extra_truncated"]) == (True, "mine")
    assert "big" not in record


def test_a_record_within_the_limit_is_whole(lines: Lines) -> None:
    log.info("fits", extra={"a": "x" * 8000, "b": "y" * 8000})
    log.info("one more byte does not", extra={"a": "x" * 8000, "b": "y" * 8000, "c": "z" * 300})
    whole, cut = lines()
    assert size(whole) <= logs.MAX_RECORD
    assert "truncated" not in whole
    assert cut["truncated"] is True


def wide_loop() -> list[Any]:
    loop: list[Any] = []
    loop.extend([loop] * 50)
    return loop


def deep() -> dict[str, Any]:
    top: dict[str, Any] = {}
    inner = top
    for _ in range(100_000):
        inner["password"] = "ab"
        inner["next"] = {}
        inner = inner["next"]
    return top


class Endless:
    def __repr__(self) -> str:
        return repr(self)


@pytest.mark.parametrize(
    "make",
    [wide_loop, deep, Endless, lambda: range(10**9), lambda: list(range(10**6)), lambda: ["a " * 100_000] * 1000],
)
def test_hostile_structures_are_cheap(lines: Lines, make: Callable[[], Any]) -> None:
    value = make()
    lines.setup()
    started = time.perf_counter()
    log.info("as argument %s", value)
    log.info("as field", extra={"value": value})
    assert time.perf_counter() - started < 8  # without the limits one of them takes twice as long
    records = lines()
    assert len(records) == 2
    assert all(size(record) <= logs.MAX_RECORD for record in records)
    assert "'ab'" not in json.dumps(records)
    assert '"ab"' not in json.dumps(records)


def test_a_failed_format_does_not_reach_the_application(
    lines: Lines, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    lines.setup()
    handler = logging.getLogger().handlers[0]
    for error in (RecursionError, ValueError, MemoryError):
        monkeypatch.setattr(handler, "format", lambda _, error=error: raise_error(error(TOKEN)))
        log.info("private %s", TOKEN)
    assert lines() == []
    assert capsys.readouterr().err.splitlines() == [
        f"Log record from app.module lost: {name}" for name in ("RecursionError", "ValueError", "MemoryError")
    ]


# Masking


def test_secret_fields_are_masked_at_any_depth_and_length(lines: Lines) -> None:
    log.info(
        "fields",
        extra={
            "password": "ab",
            "code": 1,
            "status_code": 200,
            "keywords": "film",
            "body": {"user": [{"api_key": "x", "accessToken": "y", "name": "z"}], "Set-Cookie": "c", TOKEN: 1},
        },
    )
    (record,) = lines()
    assert (record["password"], record["code"]) == ("***", "***")
    assert (record["status_code"], record["keywords"]) == (200, "film")
    assert record["body"] == {
        "user": [{"api_key": "***", "accessToken": "***", "name": "z"}],
        "Set-Cookie": "***",
        "***": 1,
    }


@pytest.mark.parametrize("name", ["code", "invite_code", "Set-Cookie", "X-API-Key"])
@pytest.mark.parametrize("kind", [str, str.encode, lambda name: bytearray(name.encode())])
def test_secret_names_of_any_type(lines: Lines, name: str, kind: Callable[[str], Any]) -> None:
    key, value = kind(name), kind("PRIVATE")
    pairs = [(key, value), [key, value], (kind("status_code"), 200)]
    fields = {} if isinstance(key, bytearray) else {key: value, "deeper": [{key: value}]}
    log.info("%s", pairs, extra={"scope": {"headers": pairs}, "fields": fields})
    (record,) = lines()
    assert "PRIVATE" not in json.dumps(record)
    assert record["scope"]["headers"][2][1] == 200


def test_secret_as_bytes_and_not_in_utf_8(monkeypatch: pytest.MonkeyPatch, lines: Lines) -> None:
    monkeypatch.setenv("APP_SECRET", "ключ-секрет-1")
    monkeypatch.setenv("RAW_SECRET", "abc\udc80defgh")
    lines.setup()
    log.info("%s %s", "ключ-секрет-1".encode(), b"abc\x80defgh")
    log.info("%s", "failed: {b'password': b'a b', b'n': 1}")
    first, second = lines()
    assert first["message"] == "b'***' b'***'"
    assert second["message"] == "failed: {b'password': ***, b'n': 1}"


@pytest.mark.parametrize(
    "text",
    [
        # Masking makes the start much shorter, so its last characters are kept too.
        "?a=" + "x" * 49_000 + " " + "y" * 988 + TOKEN + "z" * 200_000,
        "https://host/?code=" + TOKEN * 30_000,
        "{'password': '" + f"{TOKEN} " * 30_000 + "'}",
        (TOKEN + " ") * 30_000,
        (TOKEN + " ") * 100_000,
    ],
    ids=["shrunk-start", "query", "quoted", "dense", "over-the-limit"],
)
def test_no_part_of_a_secret_is_left_where_a_text_is_cut(lines: Lines, text: str) -> None:
    for shift in range(len(TOKEN)):
        log.info("%s", " " * shift + text)
    records = lines()
    assert len(records) == len(TOKEN)
    parts = [TOKEN[i : i + 4] for i in range(len(TOKEN) - 3)]
    assert not [part for part in parts for record in records if part in record["message"]]


def test_text_too_long_to_mask(lines: Lines) -> None:
    log.info("x" * (logs.MAX_MASKED + 1))
    (record,) = lines()
    assert record["message"] == f"<text of {logs.MAX_MASKED + 1} characters>"


class Login(NamedTuple):
    user: str
    password: str


def test_named_tuples_and_headers_are_masked(lines: Lines) -> None:
    headers = [(b"cookie", b"a=b"), ("X-API-Key", "ab"), ("Accept", "json")]
    log.info("login", extra={"login": Login("u", "ab"), "headers": headers, "map": {"APIKey": "ab"}})
    (record,) = lines()
    assert record["login"] == {"user": "u", "password": "***"}
    assert record["headers"] == [["b'cookie'", "***"], ["X-API-Key", "***"], ["Accept", "json"]]
    assert record["map"] == {"APIKey": "***"}


def test_arguments_are_masked(lines: Lines) -> None:
    log.info("%s %s %d", {"password": "ab", "n": [TOKEN]}, TOKEN, 5)
    log.info("%(password)s %(n)d", {"password": "ab", "n": 5})
    log.info({"password": "ab"})
    assert [record["message"] for record in lines()] == [
        "{'password': '***', 'n': ['***']} *** 5",
        "*** 5",
        "{'password': '***'}",
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"https://api.telegram.org/bot{BOT_TOKEN}/getMe", "https://api.telegram.org/bot***/getMe"),
        ("postgresql://user:pa55@db/hub", "postgresql://***@db/hub"),
        ("redis://:pa55@cache", "redis://***@cache"),
        ("Authorization: Bearer abc.def", "Authorization: Bearer ***"),
        ("Authorization: Basic YTpi", "Authorization: Basic ***"),
        ("GET /callback?code=abc&state=def HTTP", "GET /callback?code=***&state=*** HTTP"),
        ("Login(password='a b', user='c')", "Login(password=***, user='c')"),
        ('{"api_key": "abc", "n": 1}', '{"api_key": ***, "n": 1}'),
        (r'{"password": "a\"b", "n": 1}', '{"password": ***, "n": 1}'),
        ("Set-Cookie: session=abc; Path=/", "Set-Cookie: ***"),
        ("Invalid token: expired", "Invalid token: expired"),
    ],
)
def test_known_forms_are_masked(lines: Lines, text: str, expected: str) -> None:
    log.info(text)
    log.info("%s", text, extra={"detail": text})
    first, second = lines()
    assert [first["message"], second["message"], second["detail"]] == [expected] * 3


def test_secrets_of_the_environment(monkeypatch: pytest.MonkeyPatch, lines: Lines) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:p%40ssw0rd9@db/hub")
    monkeypatch.setenv("COCKPIT_TOKEN_ROLL", "a'b\\c/d ефgh")
    monkeypatch.setenv("SHORT_PASSWORD", "cat7")
    monkeypatch.setenv("PIN_SECRET", "4321987650")
    monkeypatch.setenv("TINY_KEY", "ab")
    lines.setup()
    (warning,) = lines()
    assert (warning["level"], warning["variables"]) == ("WARNING", ["TINY_KEY"])

    secret = "a'b\\c/d ефgh"
    log.info("raw p@ssw0rd9 p%%40ssw0rd9 %s", secret, extra={"pin": 4321987650, "number": 4321})
    log.info("%r %s", secret, json.dumps(secret))
    log.info("login cat7, pw:cat7; concat77")
    first, second, third = (record for record in lines())
    assert first["message"] == "raw *** *** ***"
    assert (first["pin"], first["number"]) == ("***", 4321)
    assert "ефgh" not in second["message"]
    assert "u0435" not in second["message"]
    assert third["message"] == "login ***, pw:***; concat77"


# Setup


def test_repeated_setup_writes_once_with_the_last_values(lines: Lines, monkeypatch: pytest.MonkeyPatch) -> None:
    filters = logging.getLogger("uvicorn.error").filters[:]
    monkeypatch.setenv("LOG_LEVEL", "debug")
    for version in ("1", "2", ""):
        lines.setup(version)
    log.debug("once")
    logging.getLogger("uvicorn.error").info("server")
    logging.getLogger("uvicorn.access").info("GET /invite/abc")
    assert [(record["message"], record["version"]) for record in lines()] == [
        ("once", "unknown"),
        ("server", "unknown"),
    ]
    assert len(logging.getLogger().handlers) == 1
    assert logging.getLogger("uvicorn.error").filters == filters


def test_level(monkeypatch: pytest.MonkeyPatch, lines: Lines) -> None:
    logging.getLogger("httpx").info("HTTP Request")
    log.debug("hidden")
    assert lines() == []

    monkeypatch.setenv("LOG_LEVEL", "ERROR")
    logging.getLogger("uvicorn.error").setLevel("INFO")  # as uvicorn does when started from the command line
    lines.setup()
    logging.getLogger("uvicorn.error").info("hidden")
    logging.getLogger("httpx").warning("hidden")
    assert lines() == []


def test_invalid_level_is_info_with_a_warning(monkeypatch: pytest.MonkeyPatch, lines: Lines) -> None:
    monkeypatch.setenv("LOG_LEVEL", "misplaced-private-value")
    lines.setup()
    log.debug("hidden")
    log.info("shown")
    warning, shown = lines()
    assert (warning["level"], warning["message"]) == ("WARNING", "LOG_LEVEL is not valid, INFO is used")
    assert warning["allowed"] == list(logs.LEVELS)
    assert "misplaced" not in json.dumps(warning).lower()
    assert shown["message"] == "shown"


def test_uncaught_exceptions(lines: Lines) -> None:
    thread = threading.Thread(target=raise_error, args=(RuntimeError(TOKEN),))
    thread.start()
    thread.join()
    error = ValueError(TOKEN)
    sys.excepthook(ValueError, error, None)
    in_thread, uncaught = lines()
    assert (in_thread["level"], in_thread["error_type"]) == ("ERROR", "RuntimeError")
    assert (uncaught["level"], uncaught["stack"]) == ("CRITICAL", "ValueError: ***")


# Requests


def make_app() -> FastAPI:
    app = FastAPI()
    router = APIRouter(prefix="/films")

    @app.get("/health")
    def health() -> None: ...

    @app.get("/invite/{code}")
    def invite(code: str) -> None:
        log.info("in a worker thread")

    @app.get("/wait/{number}")
    async def wait(number: int) -> int:
        log.info("before", extra={"number": number})
        await asyncio.sleep(0.01)
        log.info("after", extra={"number": number})
        return number

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError(f"failed with {TOKEN}")

    @router.get("/{film}")
    def film(film: str) -> None: ...

    app.include_router(router)
    return app


async def get(app: Any, *paths: str) -> list[httpx.Response]:
    transport = httpx.ASGITransport(app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://app") as client:
        return await asyncio.gather(*(client.get(path, headers={"X-Request-ID": "forged"}) for path in paths))


@pytest.mark.parametrize(
    ("path", "route", "status"),
    [
        ("/invite/PRIVATE?code=PRIVATE", "/invite/{code}", 200),
        ("/films/PRIVATE", "/films/{film}", 200),
        ("/PRIVATE", "<unmatched>", 404),
        ("/boom?code=PRIVATE", "/boom", 500),
    ],
)
def test_request_record(lines: Lines, path: str, route: str, status: int) -> None:
    (response,) = asyncio.run(get(logs.RequestLog(make_app()), path))
    records = lines()
    finished = records[-1]
    assert response.status_code == status
    assert (finished["message"], finished["method"]) == ("Request finished", "GET")
    assert (finished["route"], finished["status"]) == (route, status)
    assert finished["duration_ms"] >= 0
    assert {record["request_id"] for record in records} == {response.headers["x-request-id"]}
    assert "PRIVATE" not in json.dumps(records)
    assert finished["request_id"] != "forged"


def test_healthy_check_is_quiet(lines: Lines) -> None:
    asyncio.run(get(logs.RequestLog(make_app()), "/health"))
    assert lines() == []


def test_parallel_requests_have_their_own_ids(lines: Lines) -> None:
    responses = asyncio.run(get(logs.RequestLog(make_app()), *(f"/wait/{number}" for number in range(20))))
    ids = {response.json(): response.headers["x-request-id"] for response in responses}
    assert len(set(ids.values())) == 20
    inside = [record for record in lines() if "number" in record]
    assert len(inside) == 40
    assert all(record["request_id"] == ids[record["number"]] for record in inside)


class Frozen(Exception):
    def __setattr__(self, name: str, value: object) -> None:
        raise TypeError("frozen")


@pytest.mark.parametrize("error", [RuntimeError("x"), Frozen("x"), asyncio.CancelledError()])
def test_request_id_is_cleared_after_a_failure(lines: Lines, error: BaseException) -> None:
    async def app(*_: Any) -> None:
        assert logs.request_id.get()
        raise error

    async def call() -> str | None:
        with pytest.raises(type(error)) as caught:
            await logs.RequestLog(app)({"type": "http", "method": "GET"}, None, None)  # type: ignore[arg-type]
        assert caught.value is error
        return logs.request_id.get()

    assert asyncio.run(call()) is None
    (record,) = lines()
    assert record["status"] == (None if isinstance(error, asyncio.CancelledError) else 500)


def test_request_id_is_cleared_after_a_real_cancellation(lines: Lines) -> None:
    left: list[str | None] = []

    async def main() -> None:
        started = asyncio.Event()

        async def app(*_: Any) -> None:
            started.set()
            await asyncio.sleep(60)

        async def server() -> None:
            try:
                await logs.RequestLog(app)({"type": "http", "method": "GET"}, None, None)  # type: ignore[arg-type]
            finally:
                left.append(logs.request_id.get())

        task = asyncio.create_task(server())
        await started.wait()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(main())
    assert left == [None]
    (record,) = lines()
    assert record["status"] is None
    assert record["request_id"]


def test_other_scopes_pass_through(lines: Lines) -> None:
    seen: list[str] = []

    async def app(scope: Any, *_: Any) -> None:
        seen.append(scope["type"])

    asyncio.run(logs.RequestLog(app)({"type": "lifespan"}, None, None))  # type: ignore[arg-type]
    assert seen == ["lifespan"]
    assert lines() == []


# Errors without their texts

NAME = "Ada-Synth"  # personal data: no mask could find it


@pytest.fixture
def safe(lines: Lines) -> Lines:
    lines.setup(error_text=logs.safe_error)
    return lines


def caught(error: BaseException, cause: BaseException | None = None, context: BaseException | None = None) -> Any:
    """The error with a stack and with what led to it."""
    try:
        try:
            if context:
                raise context
        except BaseException:
            raise error from cause if cause else error.__cause__
        raise error from cause
    except BaseException as result:
        if context:
            result.__cause__, result.__suppress_context__ = None, False
        return result


class MappingError(Exception, Mapping[str, str]):
    """Not only an exception: its items must not be shown instead."""

    def __getitem__(self, key: str) -> str:
        return key

    def __iter__(self) -> Iterator[str]:
        return iter([NAME])

    def __len__(self) -> int:
        return 1

    __hash__ = Exception.__hash__


def loop() -> BaseException:
    first, second = ValueError(NAME), KeyError(NAME)
    first.__cause__, second.__cause__ = second, first
    return first


def noted() -> BaseException:
    error = ValueError(NAME)
    error.add_note(NAME)
    return error


ERRORS: dict[str, Callable[[], BaseException]] = {
    "plain": lambda: ValueError(NAME),
    "note": noted,
    "cause": lambda: caught(ValueError(NAME), cause=OSError(errno.EIO, NAME)),
    "context": lambda: caught(ValueError(NAME), context=KeyError(NAME)),
    "loop": loop,
    "group": lambda: ExceptionGroup(NAME, [ValueError(NAME), ExceptionGroup(NAME, [caught(KeyError(NAME), loop())])]),
    "syntax": lambda: SyntaxError(NAME, (NAME, 1, 1, NAME)),
    "mapping": lambda: MappingError(NAME),
    "exit": lambda: SystemExit(NAME),
}
PLACES: dict[str, Callable[[BaseException], object]] = {
    "message": log.error,
    "argument": lambda error: log.error("Failed: %s %r", error, error),
    "named argument": lambda error: log.error("Failed: %(error)s", {"error": error}),
    "wrong arguments": lambda error: log.error("Failed: %d", error),
    "no place for it": lambda error: log.error("Failed", error),  # noqa: PLE1205
    "structure": lambda error: log.error("Failed: %s %s", [error, (error, {error})], {error: {"a": [error]}}),
    "message structure": lambda error: log.error({"a": [error]}),
    "field": lambda error: log.error("Failed", extra={"error": error}),
    "field structure": lambda error: log.error("Failed", extra={"data": {error: [(1, frozenset({error}))]}}),
    "stack": lambda error: log.error("Failed", exc_info=error),
    "uncaught": lambda error: sys.excepthook(type(error), error, error.__traceback__),
    "thread": lambda error: threading.excepthook(
        threading.ExceptHookArgs((type(error), error, error.__traceback__, None))
    ),
}


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("kind", ERRORS)
def test_texts_of_errors_are_replaced_everywhere(safe: Lines, kind: str, place: str) -> None:
    safe.setup(error_text=logs.safe_error)  # without the handler of pytest
    PLACES[place](ERRORS[kind]())
    records = safe()
    assert len(records) == (0 if (kind, place) == ("exit", "thread") else 1)
    assert NAME not in json.dumps(records)
    assert all(logs.HIDDEN in json.dumps(record) or place == "stack" for record in records)


def test_stack_without_texts_has_the_order_of_python(safe: Lines) -> None:
    log.error(
        "Failed", exc_info=caught(ValueError(NAME), cause=caught(OSError(errno.EIO, NAME), context=KeyError(NAME)))
    )
    (record,) = safe()
    assert record["error_type"] == "ValueError"
    stack = record["stack"]
    order = [
        f"KeyError: {logs.HIDDEN}\n\nDuring handling of the above exception, another exception occurred:\n\nTraceback",
        "OSError: EIO: Input/output error\n\nThe above exception was the direct cause of the following exception:",
        f"ValueError: {logs.HIDDEN}",
    ]
    assert [stack.index(part) for part in order] == sorted(stack.index(part) for part in order)
    assert stack.count("Traceback (most recent call last):") == 3
    assert "in caught" in stack


def test_a_suppressed_context_is_not_shown(safe: Lines) -> None:
    error = ValueError(NAME)
    error.__context__, error.__suppress_context__ = KeyError(NAME), True
    log.error("Failed", exc_info=error)
    assert "KeyError" not in safe()[0]["stack"]


def test_groups_show_their_errors(safe: Lines) -> None:
    log.error("Failed", exc_info=ExceptionGroup(NAME, [OSError(errno.EIO, NAME), KeyError(NAME)]))
    (record,) = safe()
    assert record["stack"].count("In this group:") == 2
    assert "EIO: Input/output error" in record["stack"]
    assert "KeyError" in record["stack"]


def long_chain() -> BaseException:
    error: BaseException = ValueError(NAME)
    for _ in range(5000):
        following = ValueError(NAME)
        following.__cause__, error = error, following
    return error


def deep_group() -> BaseException:
    error: Exception = ValueError(NAME)
    for _ in range(3000):  # deeper than Python can go
        error = ExceptionGroup(NAME, [error])
    return error


@pytest.mark.parametrize(
    "make", [long_chain, deep_group, lambda: ExceptionGroup(NAME, [ValueError(NAME) for _ in range(100_000)])]
)
def test_hostile_errors_are_cheap(safe: Lines, make: Callable[[], BaseException]) -> None:
    error = make()
    started = time.perf_counter()
    log.error("Failed", exc_info=error)
    assert time.perf_counter() - started < 5
    (record,) = safe()
    assert size(record) <= logs.MAX_RECORD
    assert NAME not in json.dumps(record)


def broken(error: BaseException) -> str:
    raise RuntimeError(f"{NAME} {error}")


def endless(error: BaseException) -> str:
    return endless(error)


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("function", [broken, endless, lambda error: error, lambda error: None, lambda error: [error]])
def test_a_failed_error_text_shows_nothing_and_loses_nothing(
    lines: Lines, capsys: pytest.CaptureFixture[str], function: Any, place: str
) -> None:
    lines.setup(error_text=function)
    PLACES[place](caught(ValueError(NAME), cause=KeyError(NAME)))
    (record,) = lines()
    assert NAME not in json.dumps(record)
    assert "<message hidden: error_text failed>" in json.dumps(record)
    assert NAME not in capsys.readouterr().err


def test_only_the_last_errors_of_a_long_chain_are_shown(safe: Lines) -> None:
    log.error("Failed", exc_info=long_chain())
    (record,) = safe()
    assert record["stack"].startswith("<more errors>\n")
    assert record["stack"].count("ValueError") <= logs.MAX_ERRORS


@pytest.mark.parametrize("rest", ["", "x" * 20_000])
def test_error_text_is_masked_and_cut_too(lines: Lines, rest: str) -> None:
    lines.setup(error_text=lambda error: f"{TOKEN} {BOT_TOKEN} password=ab {rest}")
    log.error("Failed: %s", ValueError(), exc_info=ValueError())
    log.error("Failed", extra={"error": ValueError(), "token": ValueError()})
    records = lines()
    assert records[1]["error"].startswith("*** *** password=***")
    assert len(records[1]["error"]) < logs.MAX_TEXT + 10
    assert records[1]["token"] == "***"
    assert all(size(record) <= logs.MAX_RECORD for record in records)
    for secret in (TOKEN, BOT_TOKEN, "password=ab"):
        assert secret not in json.dumps(records)


def test_other_values_do_not_change_with_error_text(safe: Lines) -> None:
    log.info("%s %d", "text", 5, extra={"n": 1.5, "list": [1, None], "password": "ab"})
    (record,) = safe()
    assert (record["message"], record["n"], record["list"], record["password"]) == ("text 5", 1.5, [1, None], "***")


def test_a_lost_task_does_not_show_its_error(safe: Lines) -> None:
    async def fail() -> None:
        raise ValueError(NAME)

    async def main() -> None:
        asyncio.get_running_loop().call_soon(lambda value: raise_error(ValueError(value)), NAME)
        task = asyncio.create_task(fail(), name=NAME)
        await asyncio.wait([task])

    asyncio.run(main())
    records = safe()
    assert NAME not in json.dumps(records)
    assert sorted(record["message"] for record in records) == [
        "Exception in callback",
        "Task exception was never retrieved",
    ]
    assert [record["error_type"] for record in records] == ["ValueError"] * 2


@pytest.mark.parametrize(
    ("message", "arguments", "expected"),
    [
        ("Executing %s took %.3f seconds", (NAME, 1.5), "Executing %s took %.3f seconds"),
        (f"Task was destroyed but it is pending!\ntask: {NAME}", (), "Task was destroyed but it is pending!"),
        (f"Exception in callback {NAME}(1)\nhandle: {NAME}", (), "Exception in callback"),
        # No separator helps in these, so nothing of them is shown.
        (f"Address {NAME} is already in use", (), logs.HIDDEN),
        (f"Task exception was never retrieved {NAME}", (), logs.HIDDEN),
        (f"{NAME} exception was never retrieved", (), logs.HIDDEN),
        ("%r was closed by peer", (NAME,), logs.HIDDEN),
        (ValueError(NAME), (), logs.HIDDEN),
        (Broken(), (), logs.HIDDEN),
    ],
)
def test_only_known_messages_of_asyncio_are_shown(
    safe: Lines, message: object, arguments: tuple[object, ...], expected: str
) -> None:
    safe.setup(error_text=logs.safe_error)
    logging.getLogger("asyncio").error(message, *arguments)
    assert [record["message"] for record in safe()] == [expected]


def test_interrupt_does_not_show_the_errors_before_it(safe: Lines, capsys: pytest.CaptureFixture[str]) -> None:
    error = caught(KeyboardInterrupt(), context=ValueError(NAME))
    sys.excepthook(KeyboardInterrupt, error, error.__traceback__)
    assert capsys.readouterr().err == "KeyboardInterrupt\n"
    assert safe() == []


class DriverError(Exception):
    def __init__(self, orig: object) -> None:
        super().__init__(NAME)
        self.orig = orig


class SystemWithOrig(OSError):
    orig = NAME  # not an exception, so not the error of a driver


def query(sql: str, *values: object) -> sqlite3.Error:
    with contextlib.closing(sqlite3.connect(":memory:")) as connection:
        connection.execute("CREATE TABLE users (id INTEGER UNIQUE, name TEXT NOT NULL)")
        connection.execute("INSERT INTO users VALUES (1, 'a')")
        with pytest.raises(sqlite3.Error) as error:
            connection.execute(sql, values).fetchall()
    return error.value


@pytest.mark.parametrize(
    ("make", "expected"),
    [
        (lambda: ConnectionRefusedError(errno.ECONNREFUSED, NAME), "ECONNREFUSED: Connection refused"),
        (lambda: FileNotFoundError(errno.ENOENT, NAME, NAME), "ENOENT: No such file or directory"),
        (lambda: OSError(NAME), logs.HIDDEN),
        (lambda: OSError(99999, NAME), logs.HIDDEN),
        (lambda: OSError([NAME], NAME), logs.HIDDEN),
        (lambda: socket.gaierror(8, NAME), "host name not found"),
        (lambda: socket.herror(1, NAME), "host name not found"),
        (lambda: ssl.SSLError(1, NAME), "TLS failed"),
        (lambda: urllib.error.URLError(NAME), logs.HIDDEN),
        (
            lambda: query("INSERT INTO users VALUES (1, ?)", NAME),
            "SQLITE_CONSTRAINT_UNIQUE",
        ),
        (
            lambda: query("INSERT INTO users VALUES (2, NULL)"),
            "SQLITE_CONSTRAINT_NOTNULL",
        ),
        (lambda: query("SELECT json_extract('{}', ?)", NAME), f"SQLITE_ERROR: {logs.HIDDEN}"),
        (lambda: query(f"SELECT 1 '{NAME}' '{NAME}'"), "SQLITE_ERROR: syntax error"),
        (lambda: query(f"SELECT [{NAME}] FROM users"), "SQLITE_ERROR: no such column"),
        (lambda: sqlite3.IntegrityError("UNIQUE constraint failed: users.id"), logs.HIDDEN),
        (lambda: DriverError(query(f"SELECT * FROM [{NAME}]")), "SQLITE_ERROR: no such table"),
        (lambda: DriverError(NAME), logs.HIDDEN),
        (lambda: SystemWithOrig(errno.EIO, NAME), "EIO: Input/output error"),
        (lambda: ValueError(NAME), logs.HIDDEN),
    ],
)
def test_safe_error_shows_facts_only(make: Callable[[], BaseException], expected: str) -> None:
    assert logs.safe_error(make()) == expected


PERSON = "Ada_Synth"  # as a name in the schema, it looks like any other


@pytest.mark.parametrize(
    ("schema", "sql", "expected"),
    [
        (
            f"CREATE TABLE t (a, CONSTRAINT {PERSON} CHECK (a > 1))",
            "INSERT INTO t VALUES (1)",
            "SQLITE_CONSTRAINT_CHECK",
        ),
        (
            f"CREATE TABLE t (a CHECK (a <> '{PERSON}'))",
            f"INSERT INTO t VALUES ('{PERSON}')",
            "SQLITE_CONSTRAINT_CHECK",
        ),
        (f"CREATE TABLE t ({PERSON} UNIQUE)", "INSERT INTO t VALUES (1), (1)", "SQLITE_CONSTRAINT_UNIQUE"),
        (f"CREATE TABLE {PERSON} (a NOT NULL)", f"INSERT INTO {PERSON} VALUES (NULL)", "SQLITE_CONSTRAINT_NOTNULL"),
        (
            f"CREATE TABLE t (a); CREATE UNIQUE INDEX {PERSON} ON t (lower(a))",
            "INSERT INTO t VALUES ('b'), ('B')",
            "SQLITE_CONSTRAINT_UNIQUE",
        ),
        (
            "CREATE TABLE t (a); CREATE TRIGGER r BEFORE INSERT ON t BEGIN "
            f"SELECT RAISE(ABORT, 'UNIQUE constraint failed: {PERSON}'); END",
            "INSERT INTO t VALUES (1)",
            "SQLITE_CONSTRAINT_TRIGGER",
        ),
        ("", f"SELECT * FROM {PERSON}", "SQLITE_ERROR: no such table"),
        ("CREATE TABLE t (a)", f"SELECT {PERSON} FROM t", "SQLITE_ERROR: no such column"),
        ("CREATE TABLE t (a)", f"INSERT INTO t ({PERSON}) VALUES (1)", "SQLITE_ERROR: has no column named"),
        (f"CREATE TABLE {PERSON} (a)", f"CREATE TABLE {PERSON} (a)", "SQLITE_ERROR: already exists"),
        (f"CREATE TABLE t ({PERSON})", f"ALTER TABLE t ADD {PERSON}", "SQLITE_ERROR: duplicate column name"),
        ("", f"SELECT {PERSON}(1)", f"SQLITE_ERROR: {logs.HIDDEN}"),
        ("", f"DROP INDEX {PERSON}", "SQLITE_ERROR: no such index"),
    ],
)
def test_names_in_a_schema_are_data_too(schema: str, sql: str, expected: str) -> None:
    with contextlib.closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(schema)
        with pytest.raises(sqlite3.Error, match=PERSON) as error:
            connection.execute(sql)
    text = logs.safe_error(error.value)
    assert PERSON not in text
    assert text.startswith(expected)


@pytest.mark.parametrize("name", [PERSON, f"SQLITE_{PERSON}", "connect", None, [PERSON]])
def test_the_code_of_sqlite_must_be_a_real_one(name: object) -> None:
    error = sqlite3.OperationalError(PERSON)
    error.sqlite_errorname = name  # type: ignore[assignment]
    assert logs.safe_error(error) == logs.HIDDEN


# Compatibility


def test_the_arguments_of_1_4_still_work() -> None:
    assert str(inspect.signature(logs.setup)).startswith("(service: str, version: str, *, ")
    assert list(inspect.signature(logs.JsonFormatter).parameters) == ["service", "version", "masker"]


def test_without_error_text_the_texts_of_errors_stay(lines: Lines) -> None:
    error = caught(ValueError("sheet failed"), cause=OSError(errno.EIO, "disk"))
    error.add_note("a note")
    log.error("Failed: %s %r", error, error, exc_info=error, extra={"error": error, "list": [error]})
    logging.getLogger("asyncio").error("lost\n%s", error)
    first, second = lines()
    assert first["message"] == "Failed: sheet failed ValueError('sheet failed')"
    assert (first["error"], first["list"]) == ("sheet failed", ["sheet failed"])
    assert first["stack"] == logging.Formatter().formatException((type(error), error, error.__traceback__))
    assert second["message"] == "lost\nsheet failed"


def test_the_last_setup_decides_about_the_texts(safe: Lines) -> None:
    safe.setup()
    log.error("%s", ValueError("shown"))
    safe.setup(error_text=logs.safe_error)
    log.error("%s", ValueError(NAME))
    assert [record["message"] for record in safe()] == ["shown", logs.HIDDEN]


# Another stream


@pytest.mark.parametrize("name", ["httpx", "httpcore", "urllib3", "aiosqlite"])
def test_libraries_that_write_values_are_quiet_at_debug(
    monkeypatch: pytest.MonkeyPatch, lines: Lines, name: str
) -> None:
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    lines.setup()
    log.debug("shown")
    logging.getLogger(name).info("PRIVATE")
    logging.getLogger(name).warning("shown too")
    assert [record["message"] for record in lines()] == ["shown", "shown too"]


def test_another_stream(lines: Lines, capsys: pytest.CaptureFixture[str]) -> None:
    other = io.StringIO()
    lines.setup(stream=other)
    log.info("there")
    sys.excepthook(ValueError, ValueError(TOKEN), None)
    assert lines() == []
    first, second = map(json.loads, other.getvalue().splitlines())
    assert (first["message"], second["stack"]) == ("there", "ValueError: ***")
    other.close()
    log.info("private %s", TOKEN)  # a closed stream
    assert capsys.readouterr().err == "Log record from app.module lost: ValueError\n"


WRITER = """
import logging
import sys
import threading
from hub_kit import logs

stream = {"stdout": None, "stderr": sys.stderr}[sys.argv[1]]
logs.setup("roll", "1", stream=stream, error_text=logs.safe_error)
if stream:
    print("result", flush=True)

def fail():
    raise ValueError("Ada-" + "Synth")

for number in range(100):
    logging.getLogger("roll").info("large", extra={"a": "x" * 7900, "b": "y" * 7900})
thread = threading.Thread(target=fail)
thread.start()
thread.join()
fail()
"""


@pytest.mark.parametrize("name", ["stdout", "stderr"])
@pytest.mark.parametrize("processes", [1, pytest.param(4, marks=lock_pipe)])
def test_processes_share_a_stream(name: str, processes: int) -> None:
    reader, writer = os.pipe()
    environment = {"PYTHONPATH": str(Path(logs.__file__).parents[1]), "PYTHONDONTWRITEBYTECODE": "1"}
    other = "stderr" if name == "stdout" else "stdout"
    children = [
        subprocess.Popen(
            [sys.executable, "-c", WRITER, name],
            env=environment,
            **{name: writer, other: subprocess.PIPE},  # type: ignore[call-overload]
        )
        for _ in range(processes)
    ]
    os.close(writer)
    with os.fdopen(reader, "rb", buffering=0) as pipe:
        output = b""
        while part := pipe.read(3000):  # slowly, so that the pipe stays full
            output += part
            time.sleep(0.0002)
    rest = [child.communicate(timeout=20) for child in children]
    assert [child.returncode for child in children] == [1] * processes
    assert {text for pair in rest for text in pair if text is not None} == {b"" if name == "stdout" else b"result\n"}
    records = [json.loads(line) for line in output.splitlines()]
    assert [r["message"] for r in records].count("large") == 100 * processes
    uncaught = [r for r in records if "stack" in r]
    assert sorted(r["level"] for r in uncaught) == ["CRITICAL"] * processes + ["ERROR"] * processes
    assert b"Ada-Synth" not in output


# The ID of an update of a bot


class Dispatcher:
    """The part of aiogram that matters here: it writes about an update inside and after ``feed_update``."""

    def __init__(self) -> None:
        self.background: list[asyncio.Task[None]] = []

    async def feed_update(self, number: int) -> None:
        try:
            log.info("handler", extra={"number": number})
            self.background.append(asyncio.create_task(self.later(number)))
            await asyncio.sleep(0.01)
            if number % 2:
                raise ValueError(NAME)
        finally:
            log.info("handled", extra={"number": number})

    async def later(self, number: int) -> None:
        await asyncio.sleep(0.03)
        log.info("background", extra={"number": number})

    async def process(self, number: int) -> None:
        try:
            await self.feed_update(number)
        except Exception:
            log.exception("failed", extra={"number": number})


class ScopedDispatcher(Dispatcher):
    async def feed_update(self, number: int) -> None:
        with logs.request_scope(f"tg-{number}"):
            await super().feed_update(number)


@pytest.mark.parametrize("parallel", [True, False])
def test_every_update_has_its_own_id(safe: Lines, parallel: bool) -> None:
    async def main() -> None:
        dispatcher = ScopedDispatcher()
        if parallel:
            await asyncio.gather(*(dispatcher.process(number) for number in range(10)))
        else:
            for number in range(10):
                await dispatcher.process(number)
                assert logs.request_id.get() is None
                log.info("between")
        await asyncio.gather(*dispatcher.background)
        log.info("between")

    asyncio.run(main())
    records = safe()
    about = [record for record in records if "number" in record]
    assert len(about) == 10 * 3 + 5
    assert all(record["request_id"] == f"tg-{record['number']}" for record in about)
    assert not any("request_id" in record for record in records if record["message"] == "between")
    assert NAME not in json.dumps(records)


def test_scopes_can_be_nested_and_cancelled(lines: Lines) -> None:
    async def main() -> None:
        with logs.request_scope("outer"):
            with logs.request_scope("inner"):
                log.info("inner")
            log.info("outer")
            with pytest.raises(asyncio.CancelledError), logs.request_scope("cancelled"):
                raise asyncio.CancelledError
            with pytest.raises(Frozen), logs.request_scope("frozen"):
                raise Frozen("x")
            log.info("outer")
        assert logs.request_id.get() is None

    asyncio.run(main())
    assert [(record["message"], record["request_id"]) for record in lines()] == [
        ("inner", "inner"),
        ("outer", "outer"),
        ("outer", "outer"),
    ]


def leave(scope: logs.request_scope, error: Exception) -> None:
    with contextlib.suppress(type(error)), scope:
        raise error


def test_an_error_keeps_the_id_of_the_scope_where_it_was_raised(lines: Lines) -> None:
    error = ValueError("x")
    with contextlib.suppress(ValueError), logs.request_scope("outer"):
        try:
            with logs.request_scope("middle"), logs.request_scope("inner"):
                raise error
        except ValueError:
            log.exception("in outer")
            log.info("something else")
            raise
    log.error("after", exc_info=error)
    assert [(record["message"], record["request_id"]) for record in lines()] == [
        ("in outer", "inner"),
        ("something else", "outer"),
        ("after", "inner"),
    ]


def test_an_error_of_a_task_keeps_its_scope(lines: Lines) -> None:
    async def work() -> None:
        with logs.request_scope("inner"):
            raise ValueError("x")

    async def main() -> None:
        with logs.request_scope("outer"):
            await asyncio.create_task(work())

    with pytest.raises(ValueError, match="x") as error:
        asyncio.run(main())
    log.error("after", exc_info=error.value)
    assert lines()[0]["request_id"] == "inner"


def test_an_error_raised_again_gets_the_new_id(lines: Lines) -> None:
    error = ValueError("one object for all")
    leave(logs.request_scope("tg-1"), error)
    leave(logs.request_scope("tg-2"), error)
    log.error("after", exc_info=error)
    with logs.request_scope("tg-3"):
        log.error("inside", exc_info=error)
    assert [record["request_id"] for record in lines()] == ["tg-2", "tg-3"]


def test_a_new_error_belongs_to_its_own_scope(lines: Lines) -> None:
    error = KeyError("y")
    with contextlib.suppress(KeyError), logs.request_scope("outer"):
        try:
            with logs.request_scope("inner"):
                raise ValueError("x")
        except ValueError as cause:
            raise error from cause
    log.error("after", exc_info=error)
    assert lines()[0]["request_id"] == "outer"


def test_an_id_set_by_hand_wins_as_in_1_4(lines: Lines) -> None:
    error = ValueError("x")
    leave(logs.request_scope("tg-1"), error)
    token = logs.request_id.set("by hand")
    log.error("inside", exc_info=error)
    logs.request_id.reset(token)
    assert lines()[0]["request_id"] == "by hand"


def test_a_scope_works_once(lines: Lines) -> None:
    scope = logs.request_scope("tg-1")
    with scope:
        with pytest.raises(RuntimeError, match="works once"), scope:
            pytest.fail("entered again")
        log.info("the ID is still there")
    with pytest.raises(RuntimeError, match="works once"), scope:
        pytest.fail("entered again")
    assert logs.request_id.get() is None
    assert lines()[0]["request_id"] == "tg-1"


# The real output of Uvicorn

SERVICE = """
import logging
import os
import uvicorn
from fastapi import FastAPI, WebSocket
from hub_kit import logs

logs.setup("roll", "0.9.0")
app = FastAPI()

@app.middleware("http")
async def headers(request, call_next):
    return await call_next(request)

@app.get("/invite/{code}")
def invite(code: str):
    logging.getLogger("roll").info("Login %s", {"password": "PRIVATE"}, extra={"body": {"token": "PRIVATE"}})
    return os.getpid()

@app.get("/boom")
def boom():
    raise RuntimeError("PRIVATE-from-environment")

@app.get("/large")
def large():
    for _ in range(20):
        logging.getLogger("roll").info("large", extra={"a": "x" * 7900, "b": "y" * 7900})

@app.websocket("/ws/{code}")
async def ws(socket: WebSocket, code: str):
    if code == "PRIVATE-refused":
        return await socket.close()
    await socket.accept()
    await socket.send_text("ready")
    if code == "PRIVATE-boom":
        raise RuntimeError("PRIVATE-from-environment")

app = logs.RequestLog(app)
if __name__ == "__main__":
    level = os.environ.get("UVICORN_LEVEL")
    ws = os.environ.get("UVICORN_WS", "auto")
    uvicorn.run(app, port=int(os.environ["PORT"]), log_config=None, access_log=False, log_level=level, ws=ws)
"""
# As a launcher module does it: the workers import the service again.
LAUNCHER = """
import os
import uvicorn
from hub_kit import logs

if __name__ == "__main__":
    logs.setup("roll", "0.9.0")
    port = int(os.environ["PORT"])
    uvicorn.run("service:app", port=port, workers=2, log_config=None, access_log=False)
"""
SECRET_HEADERS = {"Referer": "PRIVATE", "Cookie": "a=PRIVATE", "Authorization": "PRIVATE"}
CLI = ["-m", "uvicorn", "service:app", "--port", "{port}"]


class Server:
    """A real Uvicorn in its own process group. Its output goes to files, as several processes may write."""

    def __init__(self, folder: Path, command: list[str], slow_pipe: bool = False, **environment: str) -> None:
        (folder / "service.py").write_text(SERVICE)
        (folder / "launcher.py").write_text(LAUNCHER)
        self.out, self.err = folder / "out", folder / "err"
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            self.port = free.getsockname()[1]
        environment |= {
            "PYTHONPATH": str(Path(logs.__file__).parents[1]),
            "PYTHONDONTWRITEBYTECODE": "1",
            "APP_TOKEN": "PRIVATE-from-environment",
            "PORT": str(self.port),
        }
        arguments = [part.format(port=self.port) for part in command]
        target = os.fdopen(self.slow_pipe(), "w") if slow_pipe else self.out.open("w")
        with target as out, self.err.open("w") as err:
            self.process = subprocess.Popen(
                [sys.executable, *arguments],
                cwd=folder,
                env=environment,
                stdout=out,
                stderr=err,
                start_new_session=True,
            )

    def slow_pipe(self) -> int:
        """A pipe as Docker has it, with a reader that keeps it full."""
        reader, writer = os.pipe()

        def copy() -> None:
            with self.out.open("wb", buffering=0) as out, os.fdopen(reader, "rb", buffering=0) as pipe:
                while part := pipe.read(3000):
                    out.write(part)
                    time.sleep(0.0002)

        self.reader = threading.Thread(target=copy, daemon=True)
        self.reader.start()
        return writer

    def __enter__(self) -> "Server":
        try:
            self.wait_for(lambda: self.records("Application startup complete."))
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_: object) -> None:
        self.process.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.process.wait(10)
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self.process.pid, signal.SIGKILL)
        self.process.wait()

    def wait_for(self, ready: Callable[[], Any]) -> Any:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and self.process.poll() is None:
            if result := ready():
                return result
            time.sleep(0.05)
        pytest.fail(f"The server is not ready.\n{self.out.read_text()}\n{self.err.read_text()}")

    def records(self, message: str = "") -> list[dict[str, Any]]:
        lines = self.out.read_text().split("\n")[:-1]
        return [record for record in map(json.loads, lines) if message in record["message"]]

    def get(self, path: str) -> tuple[int, str, str]:
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", headers=SECRET_HEADERS)
        try:
            with urllib.request.urlopen(request, timeout=10) as answer:
                return answer.status, answer.headers["x-request-id"], answer.read().decode()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.headers["x-request-id"], ""


@pytest.mark.parametrize(
    ("command", "plain_parent"),
    [
        (["service.py"], False),
        (CLI, False),
        (["launcher.py"], False),
        ([*CLI, "--workers", "2"], True),
        ([*CLI, "--reload"], True),
    ],
    ids=["code", "cli", "code-workers", "cli-workers", "cli-reload"],
)
def test_uvicorn_output_is_json_without_secrets(tmp_path: Path, command: list[str], plain_parent: bool) -> None:
    with Server(tmp_path, command) as server:
        paths = ("/invite/PRIVATE?code=PRIVATE", "/boom?state=PRIVATE", "/PRIVATE")
        answers = {status: request_id for status, request_id, _ in map(server.get, paths)}

    # Uvicorn's own parent process never imports the service. It writes plain text about processes to stderr.
    errors = server.err.read_text()
    assert bool(errors) is plain_parent
    assert "PRIVATE" not in server.out.read_text() + errors
    records = server.records()
    assert {record["service"] for record in records} == {"roll"}
    assert not any("color_message" in record for record in records)
    finished = {record["status"]: record["request_id"] for record in server.records("Request finished")}
    assert finished == answers
    assert finished.keys() == {200, 404, 500}
    (failure,) = (record for record in records if "stack" in record)
    assert failure["stack"].endswith("RuntimeError: ***")
    assert failure["request_id"] == answers[500]


@lock_pipe
def test_records_of_workers_are_not_mixed(tmp_path: Path) -> None:
    with Server(tmp_path, [*CLI, "--workers", "4"], slow_pipe=True) as server:
        threads = [threading.Thread(target=server.get, args=("/large",)) for _ in range(24)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    server.reader.join(20)
    assert len(server.records("large")) == 24 * 20  # every line is JSON, none is lost


def test_logs_after_a_reload(tmp_path: Path) -> None:
    with Server(tmp_path, [*CLI, "--reload"]) as server:
        before = server.get("/invite/PRIVATE")[2]
        service = tmp_path / "service.py"
        service.write_text(SERVICE.replace('"0.9.0"', '"0.9.1"'))
        for attempt in range(1, 11):  # a change before the first scan of the files is not noticed
            os.utime(service, (time.time() + attempt * 5,) * 2)
            time.sleep(0.6)
            if "detected changes" in server.err.read_text():
                break
        server.wait_for(lambda: [r for r in server.records("startup complete") if r["version"] == "0.9.1"])
        status, request_id, after = server.get("/invite/PRIVATE")
    assert status == 200
    assert before != after
    assert [r["version"] for r in server.records("Request finished") if r["request_id"] == request_id] == ["0.9.1"]
    assert "PRIVATE" not in server.out.read_text() + server.err.read_text()


@pytest.mark.parametrize("implementation", ["websockets", "websockets-sansio"])
@pytest.mark.parametrize(
    ("command", "environment"),
    [
        ([*CLI, "--ws", "{ws}"], {}),
        ([*CLI, "--ws", "{ws}"], {"LOG_LEVEL": "DEBUG"}),
        # uvicorn applies its own log_level after setup().
        (["service.py"], {"LOG_LEVEL": "DEBUG", "UVICORN_LEVEL": "debug"}),
    ],
    ids=["cli", "cli-debug", "code-debug"],
)
def test_websocket_addresses_are_not_logged(
    tmp_path: Path, implementation: str, command: list[str], environment: dict[str, str]
) -> None:
    command = [part.replace("{ws}", implementation) for part in command]
    with Server(tmp_path, command, UVICORN_WS=implementation, **environment) as server:
        address = f"ws://127.0.0.1:{server.port}/ws/PRIVATE"
        for suffix in ("", "-boom"):
            with connect(
                f"{address}{suffix}?token=PRIVATE", additional_headers=SECRET_HEADERS, close_timeout=1
            ) as client:
                assert client.recv(10) == "ready"
        with pytest.raises(InvalidStatus), connect(f"{address}-refused?token=PRIVATE", close_timeout=1):
            pass
        server.wait_for(lambda: server.records("Exception in ASGI application"))
    output = server.out.read_text() + server.err.read_text()
    assert "PRIVATE" not in output
    assert not re.search("/ws/", output)

# ruff: noqa: RUF001 - Cyrillic texts are test data
import asyncio
import contextlib
import io
import json
import logging
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NamedTuple

import httpx
import pytest
from fastapi import APIRouter, FastAPI

from hub_kit import logs

TOKEN = "s3cret-value-1"
BOT_TOKEN = "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawx"
LOGGERS = ("", "uvicorn", "uvicorn.error", "uvicorn.access", "httpx", "httpcore", "urllib3")

log = logging.getLogger("app.module")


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

    def setup(self, version: str = "0.9.0") -> None:
        # Not capsys: pytest puts its own stdout and log handlers back between fixtures and the test.
        self.monkeypatch.setattr(sys, "stdout", self.stream)
        logs.setup("roll", version)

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

    monkeypatch.setenv("LOG_LEVEL", "loud")
    with pytest.raises(ValueError, match="LOG_LEVEL must be one of DEBUG"):
        lines.setup()
    log.error("the earlier setup still works")
    assert len(lines()) == 1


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


# The real output of Uvicorn

SERVICE = """
import logging
import uvicorn
from fastapi import FastAPI
from hub_kit import logs

logs.setup("roll", "0.9.0")
app = FastAPI()

@app.middleware("http")
async def headers(request, call_next):
    return await call_next(request)

@app.get("/invite/{code}")
def invite(code: str):
    logging.getLogger("roll").info("Login %s", {"password": "PRIVATE"}, extra={"body": {"token": "PRIVATE"}})

@app.get("/boom")
def boom():
    raise RuntimeError("PRIVATE-from-environment")

app = logs.RequestLog(app)
if __name__ == "__main__":
    uvicorn.run(app, port=0, log_config=None, access_log=False)
"""


@pytest.mark.parametrize("command", [["service.py"], ["-m", "uvicorn", "service:app", "--port", "0"]])
def test_uvicorn_output_is_json_without_secrets(tmp_path: Path, command: list[str]) -> None:
    (tmp_path / "service.py").write_text(SERVICE)
    environment = {"PYTHONPATH": str(Path(logs.__file__).parents[1]), "APP_TOKEN": "PRIVATE-from-environment"}
    with (tmp_path / "err").open("w+") as errors:
        server = subprocess.Popen(
            [sys.executable, *command], cwd=tmp_path, env=environment, stdout=subprocess.PIPE, stderr=errors, text=True
        )
        watchdog = threading.Timer(30, server.kill)
        watchdog.start()
        try:
            assert server.stdout
            output = []
            for line in server.stdout:
                output.append(line)
                if "running on" in line:
                    break
            assert output, (tmp_path / "err").read_text()
            address = json.loads(output[-1])["message"].split()[3]
            answers = {}
            for path in ("/invite/PRIVATE?code=PRIVATE", "/boom?state=PRIVATE", "/PRIVATE"):
                request = urllib.request.Request(
                    address + path, headers={"Referer": "PRIVATE", "Cookie": "PRIVATE", "Authorization": "PRIVATE"}
                )
                try:
                    with urllib.request.urlopen(request, timeout=10) as answer:
                        answers[answer.status] = answer.headers["x-request-id"]
                except urllib.error.HTTPError as error:
                    answers[error.code] = error.headers["x-request-id"]
                    error.close()
            server.terminate()
            output += server.stdout
        finally:
            watchdog.cancel()
            server.kill()
            server.wait()
            server.stdout and server.stdout.close()

    assert (tmp_path / "err").read_text() == ""
    assert "PRIVATE" not in "".join(output)
    records = [json.loads(line) for line in output]
    assert {record["service"] for record in records} == {"roll"}
    assert not any("color_message" in record for record in records)
    finished = {r["status"]: r["request_id"] for r in records if r["message"] == "Request finished"}
    assert finished == answers
    assert finished.keys() == {200, 404, 500}
    (failure,) = (record for record in records if "stack" in record)
    assert failure["stack"].endswith("RuntimeError: ***")
    assert failure["request_id"] == answers[500]

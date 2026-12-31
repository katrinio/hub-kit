"""Structured JSON logs on stdout: one record is one line. The format and its limits are in docs/logging.md.

Standard library only, so it needs no extra. Call ``setup`` once in the entry point of a service, then use
``logging`` as usual. ``RequestLog`` wraps an ASGI application and gives every HTTP request its ID.
"""

import contextlib
import fcntl
import json
import logging
import math
import os
import re
import sys
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping, MutableMapping
from contextvars import ContextVar
from datetime import UTC, datetime
from types import TracebackType
from typing import Any
from urllib.parse import quote, unquote, urlsplit

log = logging.getLogger(__name__)

# The ID in every record of one HTTP request. Bots and jobs set their own, such as "tg-<update_id>".
request_id: ContextVar[str | None] = ContextVar("request_id", default=None)

LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
MASK = "***"
# Docker splits longer lines into several records.
MAX_RECORD = 16 * 1024  # bytes, with the newline
MAX_TEXT = 8000  # characters
MAX_MASKED = 500_000  # characters; masking a longer text would stop the service for too long
MAX_DEPTH = 6
MAX_ITEMS = 1000  # in all structures of one record; 100 characters of a text count as one more

_RESERVED = {
    "timestamp",
    "level",
    "service",
    "version",
    "component",
    "message",
    "request_id",
    "error_type",
    "stack",
    "truncated",
}
# color_message: uvicorn repeats its message there with terminal colors.
_RECORD_FIELDS = set(vars(logging.makeLogRecord({}))) | {"message", "asctime", "color_message"}
_EXCEPTION_ID = "_hub_kit_request_id"

_SECRET_VARIABLE = re.compile(r"TOKEN|SECRET|PASSWORD|KEY|DATABASE_URL")
_SECRET_NAMES = r"passwords?|passwd|tokens?|secrets?|keys?|cookies?|authorization"
# "code" only as a whole name: status_code and country_code are not secrets.
_SECRET_FIELD = re.compile(rf"(?:^|.*[^a-z])(?:{_SECRET_NAMES})(?:[^a-z].*|$)|code|invite_code", re.DOTALL)
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_VALUE = r"""(?:b?"(?:\\.|[^"\\])*"|b?'(?:\\.|[^'\\])*'|[^\s,;&)}\]]+)"""
_PATTERNS = (
    # A Telegram bot token, also inside /bot<token>/.
    (re.compile(r"(?<!\d)\d{6,}:[\w-]{30,}"), MASK),
    # user:password@ in a URL.
    (re.compile(r"(?<=://)[^\s/@:]*:[^\s/@]+(?=@)"), MASK),
    (re.compile(r"\b((?:Bearer|Authorization: ?Basic) )\S+", re.IGNORECASE), rf"\1{MASK}"),
    (re.compile(r"""\b(Cookie: ?)[^\r\n"']+""", re.IGNORECASE), rf"\1{MASK}"),
    # Every value of a query string: ?code=...&state=...
    (re.compile(r"""([?&][^\s=&?"'#]+=)[^\s&"'#]+"""), rf"\1{MASK}"),
    # password=... and 'password': ... in the text of an object or an exception.
    (re.compile(rf"""(?i)((?<![a-z])(?:{_SECRET_NAMES})(?:=|["']\s*:\s*))(?!["']?\*\*\*){_VALUE}"""), rf"\1{MASK}"),
)


def _dump(value: object) -> bytes:
    # A lone surrogate, as in an undecodable file name, cannot be written as UTF-8: \udc80 is valid JSON.
    return json.dumps(value, ensure_ascii=False).encode("utf-8", "backslashreplace")


def _cut(text: str, limit: int) -> str:
    """At most ``limit`` characters: the start and, longer, the end, where a stack trace has its error."""
    if len(text) <= limit:
        return text
    head = limit // 4
    return f"{text[:head]}\n...\n{text[head + 5 - limit :]}"


def _fit(text: str, size: int) -> str:
    """At most ``size`` bytes of JSON. One character takes from one to six."""
    while (actual := len(_dump(text))) > size:
        text = _cut(text, min(len(text) - 1, len(text) * size // actual))
    return text


class _Budget:
    """How many more items of structures one record may hold."""

    def __init__(self) -> None:
        self.left = MAX_ITEMS

    def take(self, items: Iterable[Any]) -> Iterator[Any]:
        for item in items:
            self.left -= 1
            if self.left < 0:
                return
            yield item


class _Masker:
    """Hides secrets. A safety net: what must not be in a log must not be passed to it."""

    def __init__(self, environ: Mapping[str, str]) -> None:
        secrets = {name: value for name, value in environ.items() if value and _SECRET_VARIABLE.search(name)}
        for name, value in environ.items():
            with contextlib.suppress(ValueError):  # not every value with :// is a URL
                if "://" in value and (password := urlsplit(value).password):
                    secrets[f"{name} (password)"] = password
                    secrets[f"{name} (decoded password)"] = unquote(password)
        # Too short to look for in a text: "1" or "on" would hide half of it.
        self.too_short = sorted(name for name, value in secrets.items() if len(value) < 4)
        parts: set[str] = set()
        for value in secrets.values():
            if len(value) < 4:
                continue
            raw = os.fsencode(value)  # the environment may hold bytes that are not UTF-8
            # The same secret in a URL, in repr(), as bytes and in JSON.
            for form in {value, quote(raw, safe=""), repr(value)[1:-1], repr(raw)[2:-1], json.dumps(value)[1:-1]}:
                parts.add(re.escape(form) if len(value) >= 8 else rf"(?<!\w){re.escape(form)}(?!\w)")
        self.secrets = re.compile("|".join(sorted(parts, key=len, reverse=True))) if parts else None

    def text(self, value: object) -> str:
        try:
            text = str(value)
        except Exception:
            return f"<unprintable {type(value).__name__}>"
        # Nothing may be cut before masking: a part of a secret would not be recognized.
        if len(text) > MAX_MASKED:
            return f"<text of {len(text)} characters>"
        if self.secrets:
            text = self.secrets.sub(MASK, text)
        for pattern, replacement in _PATTERNS:
            text = pattern.sub(replacement, text)
        return _cut(text, MAX_TEXT)

    @staticmethod
    def _secret(name: object) -> bool:
        text = name.decode("latin-1") if isinstance(name, bytes | bytearray) else str(name)
        return _SECRET_FIELD.fullmatch(_CAMEL.sub("_", text).lower()) is not None

    def field(self, name: object, value: object, budget: _Budget, depth: int = 0) -> Any:
        return MASK if self._secret(name) else self.value(value, budget, depth)

    def value(self, value: object, budget: _Budget, depth: int = 0) -> Any:
        """The value as JSON can hold it, without secrets."""
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, Mapping | list | tuple | set | frozenset):
            if depth >= MAX_DEPTH:  # also stops a structure that contains itself
                return "<too deep>"
            try:
                return self._structure(value, budget, depth + 1)
            except Exception:  # such as a dict that another thread is changing
                return f"<unprintable {type(value).__name__}>"
        text = self.text(value)
        budget.left -= len(text) // 100  # long texts are the slow ones to mask
        # A number stays a number, unless it is a secret or JSON has no such number.
        if type(value) is int or (type(value) is float and math.isfinite(value)):
            with contextlib.suppress(ValueError):  # Python refuses to print an int of over 4300 digits
                return value if text == str(value) else text
        return text

    def _structure(self, value: Any, budget: _Budget, depth: int) -> Any:
        if hasattr(value, "_asdict"):  # a named tuple
            value = value._asdict()
        if isinstance(value, Mapping):
            return {self.text(key): self.field(key, item, budget, depth) for key, item in budget.take(value.items())}
        # A pair with a secret name, as in a list of headers.
        if (
            isinstance(value, list | tuple)
            and len(value) == 2
            and isinstance(value[0], str | bytes | bytearray)
            and self._secret(value[0])
        ):
            return [self.text(value[0]), MASK]
        return [self.value(item, budget, depth) for item in budget.take(value)]


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str, version: str, masker: _Masker) -> None:
        super().__init__()
        self.service, self.version, self.masker = service, version, masker

    def format(self, record: logging.LogRecord) -> str:
        budget = _Budget()
        created = datetime.fromtimestamp(record.created, UTC)
        entry: dict[str, Any] = {
            "timestamp": created.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "level": record.levelname,
            "service": self.service,
            "version": self.version,
            "component": record.name,
            "message": self._message(record, budget),
        }
        kind, error, trace = record.exc_info or (None, None, None)
        if current := request_id.get() or getattr(error, _EXCEPTION_ID, None):
            entry["request_id"] = current
        stack = []
        if kind and error:
            entry["error_type"] = kind.__name__
            stack.append(self.formatException((kind, error, trace)))
        if record.stack_info:
            stack.append(record.stack_info)
        if stack:
            entry["stack"] = self.masker.text("\n".join(stack))
        extra = {}
        for name, value in vars(record).items():
            if name not in _RECORD_FIELDS:
                key = f"extra_{name}" if name in _RESERVED else self.masker.text(name)
                extra[key] = self.masker.field(name, value, budget)
        return self._limited(entry, extra, cut=budget.left < 0).decode()

    @staticmethod
    def _limited(entry: dict[str, Any], extra: dict[str, Any], cut: bool) -> bytes:
        """At most MAX_RECORD. The required fields and the stack stay, then the extra fields that fit."""
        mark = {"truncated": True}
        line = _dump(entry | extra | (mark if cut else {}))
        if len(line) < MAX_RECORD:
            return line
        entry |= mark
        if len(_dump(entry)) >= MAX_RECORD:
            limits = {"message": MAX_RECORD // 4, "stack": MAX_RECORD // 2}
            entry = {k: _fit(v, limits.get(k, 256)) if isinstance(v, str) else v for k, v in entry.items()}
        left = MAX_RECORD - 1 - len(_dump(entry))
        for name, value in extra.items():
            size = len(_dump({name: value}))  # its two braces are the comma and the space
            if size <= left:
                entry[name] = value
                left -= size
        return _dump(entry)

    def _message(self, record: logging.LogRecord, budget: _Budget) -> str:
        """The text with its arguments. Structures are masked by field name before they become text."""

        def safe(value: object) -> object:
            # Numbers and other objects stay as they are for %d and %.1f.
            structure = isinstance(value, Mapping | list | tuple | set | frozenset)
            return self.masker.value(value, budget) if structure else value

        message, args = safe(record.msg), record.args
        if not args:
            return self.masker.text(message)
        try:
            return self.masker.text(
                str(message) % (safe(args) if isinstance(args, Mapping) else tuple(map(safe, args)))
            )
        except Exception:  # wrong arguments must not lose the record
            return self.masker.text(f"{self.masker.text(message)} {self.masker.value(args, budget)}")


class _StdoutHandler(logging.StreamHandler[Any]):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = self.format(record) + self.terminator
            with self._alone():
                self.stream.write(line)
                self.flush()
        except Exception:  # the standard one lets RecursionError out into the application
            self.handleError(record)

    @contextlib.contextmanager
    def _alone(self) -> Iterator[None]:
        """Uvicorn workers share one pipe, and Linux may mix their lines of over 4 KiB."""
        locked = False
        with contextlib.suppress(OSError, ValueError):  # not every stream is a file that can be locked
            fcntl.lockf(self.stream.fileno(), fcntl.LOCK_EX)
            locked = True
        try:
            yield
        finally:
            if locked:
                fcntl.lockf(self.stream.fileno(), fcntl.LOCK_UN)

    def handleError(self, record: logging.LogRecord) -> None:
        # The standard one prints the message and its arguments to stderr, unmasked.
        with contextlib.suppress(Exception):
            print(f"Log record from {record.name} lost: {type(sys.exception()).__name__}", file=sys.stderr)


def _safe_server_record(record: logging.LogRecord) -> bool:
    """False for the records of uvicorn that hold the URL or, at DEBUG, the headers of a WebSocket connection."""
    # A filter and not the level of the logger: uvicorn.run(log_level=...) sets that one again.
    return record.levelno >= logging.INFO and '"WebSocket %s"' not in str(record.msg)


def setup(service: str, version: str) -> None:
    """Send all logs of the process to stdout as JSON. Safe to call again: the last call wins.

    ``service`` is the value of the ``com.katrin.logs.app`` label. The level is ``LOG_LEVEL``, INFO by default.
    Secrets are read from the environment here, so call it after the environment is complete.
    """
    name = os.environ.get("LOG_LEVEL", "").strip().upper() or "INFO"
    valid = name in LEVELS
    level = logging.getLevelNamesMapping()[name] if valid else logging.INFO
    masker = _Masker(os.environ)
    handler = _StdoutHandler(sys.stdout)
    handler.setFormatter(JsonFormatter(service, version or "unknown", masker))
    # force: another handler on the root would write the same records unmasked.
    logging.basicConfig(level=level, handlers=[handler], force=True)

    # Started from the command line, uvicorn has already added its own plain text handlers and levels.
    for logger in map(logging.getLogger, ("uvicorn", "uvicorn.error", "uvicorn.access")):
        logger.handlers.clear()
        logger.setLevel(logging.NOTSET)
        logger.propagate = True
    # It writes whole URLs, with codes and tokens. RequestLog replaces it.
    logging.getLogger("uvicorn.access").disabled = True
    logging.getLogger("uvicorn.error").addFilter(_safe_server_record)  # a second time changes nothing
    # HTTP clients write every URL at INFO or DEBUG.
    for client in ("httpx", "httpcore", "urllib3"):
        logging.getLogger(client).setLevel(max(level, logging.WARNING))

    sys.excepthook = _uncaught
    threading.excepthook = _uncaught_in_thread
    if not valid:  # without the value: it may be a secret put into the wrong variable
        log.warning("LOG_LEVEL is not valid, INFO is used", extra={"allowed": LEVELS})
    if masker.too_short:
        log.warning("Secrets are too short to be masked in texts", extra={"variables": masker.too_short})


def _uncaught(kind: type[BaseException], error: BaseException, trace: TracebackType | None) -> None:
    if issubclass(kind, KeyboardInterrupt):
        sys.__excepthook__(kind, error, trace)
    else:
        log.critical("Uncaught exception", exc_info=(kind, error, trace))


def _uncaught_in_thread(args: threading.ExceptHookArgs) -> None:
    if args.exc_value and not issubclass(args.exc_type, SystemExit):
        log.error("Uncaught exception in a thread", exc_info=(args.exc_type, args.exc_value, args.exc_traceback))


Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]


class RequestLog:
    """ASGI wrapper: a new ``request_id``, the ``X-Request-ID`` header and one record per HTTP request.

    Wrap the whole application, ``RequestLog(app)``. Under ``app.add_middleware`` the answer to an unhandled
    exception is made outside of it and has no header.
    """

    def __init__(self, app: Callable[[Scope, Receive, Send], Awaitable[None]]) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # Always a new one: an ID from the client could be forged.
        current, started = uuid.uuid4().hex, time.perf_counter()
        status: int | None = None  # stays None if the request was cancelled before an answer

        async def reply(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = [*message.get("headers", ()), (b"x-request-id", current.encode())]
                message = {**message, "headers": headers}
            await send(message)

        token = request_id.set(current)
        try:
            await self.app(scope, receive, reply)
        except Exception as error:
            status = status or 500
            # The server logs the exception after the context is cleared; the formatter finds the ID here.
            with contextlib.suppress(Exception):  # an exception may forbid new attributes
                setattr(error, _EXCEPTION_ID, current)
            raise
        finally:
            try:
                self._finished(scope, status, started)
            finally:
                request_id.reset(token)

    @staticmethod
    def _finished(scope: Scope, status: int | None, started: float) -> None:
        # The template, /invite/{code}. Never the real path: it may hold a code.
        route = getattr(scope.get("route"), "path", None) or "<unmatched>"
        healthy = route == "/health" and status is not None and status < 400
        log.log(
            logging.DEBUG if healthy else logging.INFO,
            "Request finished",
            extra={
                "method": scope["method"],
                "route": route,
                "status": status,
                "duration_ms": round((time.perf_counter() - started) * 1000),
            },
        )

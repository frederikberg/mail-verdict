"""
The server's log: one JSON object per line on standard output, for whoever
runs the server. It never holds anything of a person's mail, whoever writes
the line -- this code, a library, or Python itself on a crash.

What a line may say is decided here, by where a text comes from:

- A message, or an exception's own text, is written only when it is a literal
  in the code that logs or raises it. A text put together at run time (an
  f-string, a traceback handed over as text) is withheld.
- An argument or an `extra` value is written when it is a number, an id or an
  exception; a string only under a name in `CODE_NAMES`, and only when it looks
  like a code. So a value is named: `extra={"model": model}`, never `"%s", model`.
- An exception, as `exc_info`, argument or value, becomes its class, the codes
  it carries (SQLSTATE, constraint, HTTP status) and where it happened.
- A request is logged by its route, without what it was called with.

What is left out reads `[withheld]`; `at` names the line of code to look at.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
import traceback
import warnings
from collections.abc import Iterable, Iterator, Mapping
from datetime import datetime, timezone
from types import FrameType, TracebackType
from typing import Any, TextIO
from uuid import UUID

WITHHELD = "[withheld]"

# Names under which a string is written, when it is also shaped like a code.
# Each holds a word of the code's, a protocol's or the operator's own. A name
# whose value a person or their mail can choose does not belong here.
CODE_NAMES = frozenset({
    "access_key", "action", "breaker", "categories", "category", "channel", "command",
    "consumer", "database", "dedupe_key", "event_key", "event_type", "jwks_url",
    "kept_model", "kind", "method", "model", "needs", "operation", "outcome",
    "provider", "purpose", "queue", "raised_at", "reason", "role", "service_version", "state",
    "status", "subscriber", "table", "timer", "transport", "type", "ui_directory", "worker_id",
})
_CODE = re.compile(r"[A-Za-z0-9_.:/+~{}-]{1,160}")

# What a log line may carry of an exception, where the class has it.
_EXCEPTION_CODES = ("sqlstate", "constraint_name", "table_name", "column_name", "status_code")
_MOST_FRAMES = 40

# What asyncio opens a report with. The rest of the report quotes the task.
_ASYNCIO_REPORTS = (
    "Task exception was never retrieved", "Future exception was never retrieved",
    "Task was destroyed but it is pending!",
)

_STANDARD_RECORD_ATTRS = frozenset(
    {
        "args",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "message",
        "module",
        "msecs",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "taskName",
        "thread",
        "threadName",
    }
)


def _shown(value: Any, name: str | None = None) -> Any:
    """A value as the log may carry it."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, BaseException):
        return describe_exception(value)
    if isinstance(value, str):
        # Not `value` itself: a subclass could turn into another text later.
        text = str.__str__(value)
        if _is_uuid(text) or (name in CODE_NAMES and _CODE.fullmatch(text)):
            return text
    elif isinstance(value, (list, tuple, set, frozenset)):
        return [_shown(item, name) for item in value]
    return WITHHELD


def _is_uuid(text: str) -> bool:
    try:
        return str(UUID(text)) == text.lower()
    except ValueError:
        return False


def describe_exception(exc: BaseException) -> str:
    """An exception in one line: its class, the codes it carries, and its text
    where that is known to hold no content."""
    kind = type(exc)
    parts = [kind.__name__ if kind.__module__ == "builtins"
             else f"{kind.__module__}.{kind.__name__}"]
    # SQLAlchemy keeps the driver's exception in `orig`, the driver's own
    # one, which has the constraint, being the cause of that.
    driver = getattr(exc, "orig", None)
    for name in _EXCEPTION_CODES:
        for source in (exc, driver, getattr(driver, "__cause__", None)):
            code = getattr(source, name, None)
            if isinstance(code, (int, str)) and _CODE.fullmatch(str(code)):
                parts.append(f"{name}={code}")
                break
    if isinstance(exc, OSError) and isinstance(exc.errno, int):
        parts.append(f"errno={exc.errno} ({os.strerror(exc.errno)})")
    if (text := _own_text(exc)) is not None:
        parts.append(f"- {text}")
    return " ".join(parts)


def _own_text(exc: BaseException) -> str | None:
    """The exception's message, if no content can be in it: one of the classes
    that promise so, or a literal in the function that raised it."""
    from mail_verdict.config.loader import ConfigError
    from mail_verdict.postimap.contract import ContractMismatchError
    from mail_verdict.seal.errors import SealError

    if isinstance(exc, (ConfigError, ContractMismatchError, SealError)):
        return str(exc)
    if exc.__traceback__ is None or len(exc.args) != 1:
        return None
    *_, (raised_in, _line) = traceback.walk_tb(exc.__traceback__)
    return exc.args[0] if _is_literal(exc.args[0], raised_in) else None


def _is_literal(text: Any, frame: FrameType) -> bool:
    return isinstance(text, str) and any(
        type(constant) is str and constant == text for constant in frame.f_code.co_consts
    )


def _place(filename: str, line: int | None) -> str:
    """A line of code, its path without where the installation is."""
    for root in ("/site-packages/", "/src/"):
        filename = filename.rpartition(root)[2] or filename
    return f"{filename}:{line}"


def _format_exception(exc: BaseException, seen: set[int]) -> Iterator[str]:
    """An exception and what led to it, the first cause on top as Python
    prints it: classes, codes and frames."""
    seen.add(id(exc))
    before = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    if before is not None and id(before) not in seen:
        yield from _format_exception(before, seen)
        yield "which led to:"
    frames = list(traceback.walk_tb(exc.__traceback__))
    if len(frames) > _MOST_FRAMES:
        yield f"  ({len(frames) - _MOST_FRAMES} outer frames left out)"
    for frame, line in frames[-_MOST_FRAMES:]:
        yield f"  {_place(frame.f_code.co_filename, line)} in {frame.f_code.co_name}"
    yield describe_exception(exc)
    if isinstance(exc, BaseExceptionGroup):
        for inner in exc.exceptions:
            if id(inner) not in seen:
                yield "of which:"
                yield from _format_exception(inner, seen)


class JSONFormatter(logging.Formatter):
    """Formats log records as single-line JSON objects without content."""

    def format(self, record: logging.LogRecord) -> str:
        """
        Format a log record as a single-line JSON string.

        Args:
            record: The log record to format
        """
        entry: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "at": _place(record.pathname, record.lineno),
            "message": self._message(record),
        }
        for key, value in record.__dict__.items():
            if key not in _STANDARD_RECORD_ATTRS and not key.startswith("_"):
                entry[key] = _shown(value, key)
        # uvicorn's copy of the message with terminal colours in it.
        entry.pop("color_message", None)

        if record.exc_info and record.exc_info[1] is not None:
            entry["exception"] = "\n".join(_format_exception(record.exc_info[1], set()))
        return json.dumps(entry)

    @staticmethod
    def _message(record: logging.LogRecord) -> str:
        if not _logged_as_literal(record):
            first = str(record.msg).partition("\n")[0]
            return f"{first} {WITHHELD}" if first in _ASYNCIO_REPORTS else WITHHELD
        args: Any = record.args
        if record.name == "uvicorn.access" and isinstance(args, tuple) and len(args) == 5:
            client, method, target, version, status = args
            return f'{client} "{method} {_route_of(target)} HTTP/{version}" {status}'
        if not args:
            return str(record.msg)
        if isinstance(args, Mapping):
            args = {key: _shown(value, key) for key, value in args.items()}
        else:
            args = tuple(_shown(value) for value in args)
        try:
            return str(record.msg % args)
        except (TypeError, ValueError, KeyError):
            # A withheld value where the message wants a number, or a call
            # that never matched its message.
            return f"{record.msg} {WITHHELD}"


def _logged_as_literal(record: logging.LogRecord) -> bool:
    """Whether the message is a literal of the function that logs it. That
    function is still running: a record is formatted where it is made."""
    frame: FrameType | None = sys._getframe()
    while frame is not None:
        if _is_literal(record.msg, frame):
            return True
        if frame.f_code.co_filename == record.pathname and frame.f_lineno == record.lineno:
            return False
        frame = frame.f_back
    return False


_path_words: frozenset[str] = frozenset()


def know_routes(paths: Iterable[str]) -> None:
    """Which words the access log may show of a request's path: those of the
    server's own routes. Anything else in a path was chosen by the caller."""
    global _path_words
    _path_words = frozenset(
        word for path in paths for word in path.split("/") if "{" not in word
    )


def _route_of(target: Any) -> str:
    path = str(target).partition("?")[0]
    return "/".join(
        word if word in _path_words or word.isdecimal() or _is_uuid(word) else WITHHELD
        for word in path.split("/")
    )


_LIBRARY_LOGGERS = (
    "uvicorn",
    "uvicorn.error",
    "uvicorn.access",
    "sqlalchemy.engine",
    "sqlalchemy.pool",
    "asyncio",
    "fastmcp",
    "httpx",
    "asyncpg",
    "anthropic",
)

_NOISY_LOGGERS = (
    "httpcore",
    "hpack",
    "httpx",
)


class _JSONStreamHandler(logging.StreamHandler):  # type: ignore[type-arg]
    """The root handler `setup_logging` installs.

    A distinct type so a second call replaces the handler it installed
    before without touching one anything else attached to the root
    logger.
    """

    def handleError(self, record: logging.LogRecord) -> None:
        """A line that could not be written: say where it was logged. The
        inherited one prints the message with its arguments."""
        sys.stderr.write(f"a log line failed: {_place(record.pathname, record.lineno)}\n")


def setup_logging(level: str) -> None:
    """
    Configure root logger with JSON formatter and redirect library loggers.

    Must be called before any other module logs (typically in __main__.py).

    Args:
        level: Log level string (DEBUG, INFO, WARNING, ERROR, CRITICAL)
    """
    numeric_level = getattr(logging, level.upper(), logging.INFO)

    root = logging.getLogger()
    root.setLevel(numeric_level)
    for existing in [h for h in root.handlers if isinstance(h, _JSONStreamHandler)]:
        root.removeHandler(existing)

    handler = _JSONStreamHandler(sys.stdout)
    handler.setFormatter(JSONFormatter())
    root.addHandler(handler)

    try:
        import uvicorn.config

        uvicorn.config.LOGGING_CONFIG = {  # type: ignore[assignment]
            "version": 1,
            "disable_existing_loggers": False,
        }
    except ImportError:
        pass

    for name in _LIBRARY_LOGGERS:
        lib_logger = logging.getLogger(name)
        lib_logger.handlers.clear()
        lib_logger.propagate = True

    for name in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


def log_everything(level: str) -> None:
    """
    `setup_logging` for a process of its own: what Python would print about a
    crash, a failing thread or a warning, text included, goes to the log too.

    Every process this server starts calls it before anything else.

    Args:
        level: As for `setup_logging`
    """
    setup_logging(level)
    logger = logging.getLogger("mail_verdict.process")

    def ended(
        kind: type[BaseException], exc: BaseException, _trace: TracebackType | None,
    ) -> None:
        if not issubclass(kind, KeyboardInterrupt):
            logger.critical("The process ends on an error", exc_info=exc)

    def thread_ended(failed: threading.ExceptHookArgs) -> None:
        if failed.exc_value is not None:
            logger.error("A thread ended on an error", exc_info=failed.exc_value)

    def unraisable(failed: sys.UnraisableHookArgs) -> None:
        logger.error("An error nobody could catch", exc_info=failed.exc_value)

    def warned(
        message: Warning | str, category: type[Warning], filename: str, lineno: int,
        file: TextIO | None = None, line: str | None = None,
    ) -> None:
        logger.warning(
            "A library warns",
            extra={"kind": category.__name__, "raised_at": _place(filename, lineno)},
        )

    sys.excepthook = ended
    threading.excepthook = thread_ended
    sys.unraisablehook = unraisable
    warnings.showwarning = warned

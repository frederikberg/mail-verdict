"""
What a log line may carry of a person's mail: nothing.

Each case is one way content has of getting into a line, with the word
`Zwiebelkuchen` standing for the content.
"""

from __future__ import annotations

import io
import json
import logging
import subprocess
import sys
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy.exc import IntegrityError

from mail_verdict.core.logging import JSONFormatter, know_routes

pytestmark = pytest.mark.unit

_CONTENT = "Zwiebelkuchen"


@pytest.fixture()
def lines() -> Iterator[Any]:
    """A logger of its own; call it for what it has written."""
    written = io.StringIO()
    handler = logging.StreamHandler(written)
    handler.setFormatter(JSONFormatter())
    logger = logging.getLogger(f"probe.{uuid.uuid4().hex}")
    logger.propagate, logger.disabled = False, False
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)

    class Lines:
        log = logger

        @staticmethod
        def last() -> dict[str, Any]:
            """The newest line; content anywhere in the log fails the test."""
            assert _CONTENT not in written.getvalue()
            entry: dict[str, Any] = json.loads(written.getvalue().splitlines()[-1])
            return entry

    yield Lines


class _DriverError(Exception):
    sqlstate = "23505"
    constraint_name = "orders_pkey"


def _raise(exc: BaseException) -> None:
    raise exc


class TestMessages:
    def test_a_message_put_together_at_run_time_is_withheld(self, lines: Any) -> None:
        for message in (f"Subject: {_CONTENT}", _CONTENT, "Subject: " + str(_CONTENT)):
            lines.log.warning(message)
            assert lines.last()["message"] == "[withheld]"
        assert "test_logging_content.py:" in lines.last()["at"]

    def test_text_arguments_are_withheld_and_numbers_and_ids_are_not(self, lines: Any) -> None:
        some_id = uuid.uuid4()
        lines.log.warning("Read %r of %s in %d ms", _CONTENT, some_id, 12)
        assert lines.last()["message"] == f"Read '[withheld]' of {some_id} in 12 ms"
        lines.log.warning("Read %(size)s", {"size": _CONTENT})
        assert lines.last()["message"] == "Read [withheld]"

    def test_an_unknown_name_is_withheld_and_a_known_one_carries_codes_only(
        self, lines: Any,
    ) -> None:
        lines.log.warning("x", extra={
            "title": _CONTENT, "reason": f"{_CONTENT} was refused", "model": "small-3:latest",
            "queue": ["mail", f"to {_CONTENT}"], "nested": {_CONTENT: _CONTENT},
        })
        entry = lines.last()
        assert entry["title"] == entry["reason"] == entry["nested"] == "[withheld]"
        assert entry["model"] == "small-3:latest"
        assert entry["queue"] == ["mail", "[withheld]"]


class TestExceptions:
    def test_a_database_error_names_the_constraint_and_not_the_row(self, lines: Any) -> None:
        driver = _DriverError(f"DETAIL: Failing row contains ({_CONTENT})")
        try:
            _raise(IntegrityError("INSERT", {"subject": _CONTENT}, driver))
        except IntegrityError as exc:
            lines.log.exception("Could not store it")
            text = lines.last()["exception"]
            lines.log.warning("Could not store it: %s", exc, extra={"error": exc})
        assert "IntegrityError sqlstate=23505 constraint_name=orders_pkey" in text
        assert "in _raise" in text
        assert "23505" in lines.last()["message"] and "23505" in lines.last()["error"]

    def test_every_exception_of_a_chain_and_a_group_is_named(self, lines: Any) -> None:
        try:
            try:
                _raise(KeyError(_CONTENT))
            except KeyError as first:
                raise ExceptionGroup(_CONTENT, [ValueError(_CONTENT)]) from first
        except ExceptionGroup:
            lines.log.exception("Failed")
        text = lines.last()["exception"]
        assert text.index("KeyError") < text.index("ExceptionGroup") < text.index("ValueError")

    def test_a_text_written_in_the_code_that_raises_is_kept(self, lines: Any) -> None:
        try:
            raise RuntimeError("the pool is closed")
        except RuntimeError:
            lines.log.exception("Failed")
        assert lines.last()["exception"].endswith("RuntimeError - the pool is closed")


def test_the_access_log_shows_the_route_and_not_what_it_was_called_with(lines: Any) -> None:
    know_routes(["/api/tags/{name}", "/api/search"])
    lines.log.name = "uvicorn.access"
    line = '%s - "%s %s HTTP/%s" %d'
    lines.log.info(line, "10.0.0.1:1", "GET", f"/api/search?q={_CONTENT}", "1.1", 200)
    assert lines.last()["message"] == '10.0.0.1:1 "GET /api/search HTTP/1.1" 200'
    lines.log.info(line, "10.0.0.1:1", "GET", f"/api/tags/{_CONTENT}", "1.1", 200)
    assert "/api/tags/[withheld] " in lines.last()["message"]


@pytest.mark.parametrize("crash", [
    f"raise ValueError('{_CONTENT}' + str(1))",
    f"import threading; threading.Thread(target=int, args=('{_CONTENT}',)).start()",
    f"import warnings; warnings.warn('{_CONTENT}' + str(1))",
    f"type('T', (), {{'__del__': lambda self: int('{_CONTENT}')}})()",
    f"import logging; logging.getLogger().warning('%d mails', '{_CONTENT}')",
])
def test_what_python_itself_prints_goes_through_the_log(crash: str) -> None:
    done = subprocess.run(
        [sys.executable, "-c",
         f"from mail_verdict.core.logging import log_everything; log_everything('DEBUG')\n{crash}"],
        capture_output=True, text=True, check=False, timeout=60,
    )
    assert done.stdout and _CONTENT not in done.stdout
    assert not done.stderr

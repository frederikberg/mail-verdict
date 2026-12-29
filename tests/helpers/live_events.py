"""Reading GET /api/events of a running server beside whatever a test does."""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx

from tests.setup.waiting import wait_for

_WITHIN_S = 15.0


class LiveEvents:
    """One open stream, and everything it has carried so far."""

    def __init__(self) -> None:
        self.text = ""
        self.status: int | None = None
        self.ended = threading.Event()

    def wait_for(self, text: str) -> None:
        """Until the stream has carried `text`."""
        wait_for(lambda: text in self.text, timeout_s=_WITHIN_S, interval_s=0.05,
                 description=f"{text!r} in the event stream")

    def wait_ended(self, timeout_s: float = 30.0) -> None:
        """Until the server itself has ended the stream."""
        assert self.ended.wait(timeout_s), "the stream is still open"

    @property
    def last_id(self) -> str:
        """The id to continue after."""
        ids: list[str] = re.findall(r"^id: (\S+)$", self.text, re.MULTILINE)
        return ids[-1]

    def of_type(self, name: str) -> list[dict[str, Any]]:
        """The data of every event called `name`."""
        found = []
        for block in self.text.replace("\r\n", "\n").split("\n\n"):
            fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
            if fields.get("event") == name:
                found.append(json.loads(fields["data"]))
        return found


@contextmanager
def live_events(
    client: httpx.Client, headers: dict[str, str] | None = None, **params: str,
) -> Iterator[LiveEvents]:
    """The stream as `client` sees it, or as `headers` say, connected."""
    events = LiveEvents()
    left = threading.Event()
    own = httpx.Client(
        base_url=client.base_url, headers=client.headers, timeout=None,
        event_hooks=client.event_hooks,
    )
    own.headers.update(headers or {})

    def read() -> None:
        try:
            with own.stream("GET", "/api/events", params=params) as response:
                events.status = response.status_code
                for chunk in response.iter_text():
                    events.text += chunk
                    if left.is_set():
                        return
        except httpx.HTTPError:
            # Closed from this side, or the server went.
            pass
        finally:
            events.ended.set()

    thread = threading.Thread(target=read, daemon=True)
    thread.start()
    try:
        wait_for(lambda: events.status, timeout_s=_WITHIN_S, interval_s=0.05,
                 description="the event stream opened")
        assert events.status == 200, events.status
        if "last-event-id" not in own.headers:
            events.wait_for("event: connected")
        yield events
    finally:
        left.set()
        own.close()

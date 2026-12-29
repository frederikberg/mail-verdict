"""The keeper's log: plain lines on standard output, none of them with a key or a secret."""

from __future__ import annotations

import time

_REPEAT_AFTER = 60.0
_said: dict[str, float] = {}


def say(message: str) -> None:
    """Print one line; the same line again only after a minute, so a loop cannot flood the log."""
    now = time.monotonic()
    if now - _said.get(message, -_REPEAT_AFTER) >= _REPEAT_AFTER:
        if len(_said) > 1000:
            _said.clear()
        _said[message] = now
        print(message, flush=True)

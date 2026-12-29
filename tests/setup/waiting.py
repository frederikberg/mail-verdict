"""
Waiting for something another service does: poll the real condition with a
bound, and fail naming what never happened. A fixed sleep is either too short
on a busy machine or time lost on every other one.
"""

from __future__ import annotations

import time
from collections.abc import Callable


def wait_for[T](
    check: Callable[[], T | None], *, timeout_s: float = 30.0, interval_s: float = 0.5,
    description: str,
) -> T:
    """Poll `check` until it returns a truthy value, and return that.

    Raises:
        TimeoutError: It never did; names `description` and the last value
    """
    deadline = time.monotonic() + timeout_s
    seen: T | None = None
    while time.monotonic() < deadline:
        seen = check()
        if seen:
            return seen
        time.sleep(interval_s)
    raise TimeoutError(
        f"{description} did not happen within {timeout_s}s (last observed: {seen!r})"
    )

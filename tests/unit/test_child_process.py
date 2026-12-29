"""A process beside the web process ends when that one is gone, whatever hangs."""

from __future__ import annotations

import subprocess
import sys

_HANGS_WHILE_STOPPING = """
import asyncio
from mail_verdict.processes import child

class Runtime:
    @classmethod
    async def start(cls, *_args):
        return cls()

    async def stop(self):
        await asyncio.Event().wait()

child.Runtime, child._END_WITHIN_SECONDS = Runtime, 0.5
child.get_config = lambda: None
asyncio.run(child.run("writer", 0, None))
"""


def test_a_shutdown_that_never_returns_does_not_keep_the_process() -> None:
    process = subprocess.Popen(
        [sys.executable, "-c", _HANGS_WHILE_STOPPING], stdin=subprocess.PIPE,
    )
    assert process.stdin is not None
    process.stdin.close()  # The web process is gone, however it went.
    try:
        assert process.wait(timeout=60) == 1
    finally:
        process.kill()

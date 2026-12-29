"""
What a process started by the web process runs.

    python -m mail_verdict.processes.child search <index> <socket>
    python -m mail_verdict.processes.child writer

It ends on SIGTERM, and when its standard input closes: that is the web
process gone, however it went.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
from typing import cast

from mail_verdict.background.registry import Process
from mail_verdict.config import get_config
from mail_verdict.core.logging import log_everything
from mail_verdict.processes.runtime import Runtime
from mail_verdict.processes.search import SearchServer

logger = logging.getLogger(__name__)

_LOWEST_PRIORITY = 19
_RELOAD_SETTINGS_SECONDS = 10.0
# A little longer than the web process waits for this one, if it is still there.
_END_WITHIN_SECONDS = 10.0


async def _parent_gone() -> None:
    """Returns when standard input closes."""
    reader = asyncio.StreamReader()
    await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin,
    )
    await reader.read()


async def _follow_settings(runtime: Runtime) -> None:
    """Read the settings again: they are changed in the web process."""
    while True:
        await asyncio.sleep(_RELOAD_SETTINGS_SECONDS)
        try:
            await runtime.services.settings.load()
        except Exception:
            logger.exception("Could not read the settings again")


async def run(process: Process, index: int, socket_path: str | None) -> None:
    """Run one process until it is told to end."""
    ended = asyncio.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(signum, ended.set)
    runtime = await Runtime.start(get_config(), process, index)
    server = None
    tasks = {asyncio.create_task(_follow_settings(runtime))}
    waits = {asyncio.create_task(ended.wait()), asyncio.create_task(_parent_gone())}
    try:
        if socket_path is not None:
            server = SearchServer(runtime.background.search_operations, socket_path)
            await server.start()
        await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
    finally:
        # Closing a connection to a database that went at the same moment can
        # wait forever, and nobody may be left to end this process.
        asyncio.get_running_loop().call_later(_END_WITHIN_SECONDS, os._exit, 1)
        for task in tasks | waits:
            task.cancel()
        if server is not None:
            await server.stop()
        await runtime.stop()


def main() -> None:
    """Entry point."""
    from mail_verdict_keeper.memory import harden

    log_everything("INFO")
    harden()
    logging.getLogger().setLevel(get_config().server.log_level.upper())
    process = cast("Process", sys.argv[1])
    if process == "writer":
        os.nice(_LOWEST_PRIORITY)
        asyncio.run(run(process, 0, None))
    else:
        asyncio.run(run(process, int(sys.argv[2]), sys.argv[3]))


if __name__ == "__main__":
    main()

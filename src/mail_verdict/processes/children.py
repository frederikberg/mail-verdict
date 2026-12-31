"""Starts the search processes and the writer, and starts them again."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

from mail_verdict.processes import SEARCH_PROCESSES, STOP_GRACE_SECONDS
from mail_verdict.processes.search import SearchClient, set_search_client

logger = logging.getLogger(__name__)

_FIRST_PAUSE_SECONDS = 1.0
_LONGEST_PAUSE_SECONDS = 60.0
# How long the writer lets the search processes go first.
_SEARCH_FIRST_SECONDS = 60.0
_LOOK_AGAIN_SECONDS = 0.2
# A process that ran this long ended for a new reason, not the last one.
_SETTLED_SECONDS = 60.0
# What the system takes of a socket's path, in bytes: `sun_path` less its end.
_LONGEST_SOCKET_PATH = 107


class Children:
    """The processes beside the web process, for as long as it runs."""

    def __init__(self) -> None:
        self._sockets = Path()
        self._tasks: list[asyncio.Task[None]] = []

    async def start(self) -> None:
        """
        Start them. A search asked before they listen finds no process.

        Raises:
            RuntimeError: The folder for temporary files is so deep that no
                search process could open its socket there
        """
        self._sockets = Path(tempfile.mkdtemp(prefix="mail-verdict-"))
        paths = [str(self._sockets / f"search-{i}") for i in range(SEARCH_PROCESSES)]
        if (length := len(os.fsencode(paths[-1]))) > _LONGEST_SOCKET_PATH:
            shutil.rmtree(self._sockets, ignore_errors=True)
            message = (
                f"Search cannot start: its socket {paths[-1]} would be {length} bytes long, and "
                f"the system takes {_LONGEST_SOCKET_PATH}. Point TMPDIR at a shorter folder."
            )
            # Said here: what is logged of an exception is its class alone.
            logger.error(message)
            raise RuntimeError(message)
        set_search_client(SearchClient(paths))
        commands = [["search", str(i), path] for i, path in enumerate(paths)] + [["writer"]]
        self._tasks = [
            asyncio.create_task(self._keep(command), name=f"process-{command[0]}")
            for command in commands
        ]

    async def stop(self) -> None:
        """End them, and wait until they are gone."""
        set_search_client(None)
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        shutil.rmtree(self._sockets, ignore_errors=True)

    async def _search_answers(self) -> None:
        """Returns once every search process listens, or after a while. Each
        takes seconds of a CPU to start, and somebody may be waiting for them;
        nobody waits for the writer."""
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(_SEARCH_FIRST_SECONDS):
                while len(list(self._sockets.glob("search-*"))) < SEARCH_PROCESSES:
                    await asyncio.sleep(_LOOK_AGAIN_SECONDS)

    async def _keep(self, command: list[str]) -> None:
        """Run one process, again whenever it ends."""
        pause = _FIRST_PAUSE_SECONDS
        if command[0] == "writer":
            await self._search_answers()
        while True:
            started = time.monotonic()
            if command[0] == "search":
                Path(command[2]).unlink(missing_ok=True)
            child = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "mail_verdict.processes.child", *command,
                stdin=asyncio.subprocess.PIPE,
                env={
                    **os.environ,
                    # Without it the interpreter would let a debugger in, and
                    # refuses to hold keys.
                    "PYTHON_DISABLE_REMOTE_DEBUG": "1",
                    # numpy's arithmetic would otherwise keep a thread per core
                    # spinning for a search that needs a few milliseconds of one.
                    "OPENBLAS_NUM_THREADS": "1",
                },
            )
            try:
                code = await child.wait()
            except asyncio.CancelledError:
                await _end(child)
                raise
            if time.monotonic() - started > _SETTLED_SECONDS:
                pause = _FIRST_PAUSE_SECONDS
            logger.error(
                "A process of this server ended; starting it again",
                extra={"role": command[0], "exit_code": code, "delay": pause},
            )
            await asyncio.sleep(pause)
            pause = min(pause * 2, _LONGEST_PAUSE_SECONDS)


async def _end(child: asyncio.subprocess.Process) -> None:
    with contextlib.suppress(ProcessLookupError):
        child.terminate()
        try:
            await asyncio.wait_for(child.wait(), STOP_GRACE_SECONDS)
        except TimeoutError:
            child.kill()
            await child.wait()

"""Exit when a process appears in this container that the keeper did not start.

The keeper starts no process at all, so anything else in its process namespace came from outside:
a shell opened in the container, an exec health check, a debug container attached to it. The
kernel counts every process and thread it creates in the namespace (the last field but one of
/proc/loadavg names the newest), so a process that lived for a millisecond between two looks is
noticed as well: the count moved further than this process's own new threads explain.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from mail_verdict_keeper.notice import say

LOOK_EVERY = 0.2
EXIT_STATUS = 70


class Tripwire:
    """What the namespace looked like at the last look."""

    def __init__(self, proc: Path = Path("/proc")) -> None:
        """Refuse a namespace that is shared from the start."""
        self._proc = proc
        self._newest = self._newest_id()
        self._threads = self._own_threads()
        if found := self.strangers():
            raise RuntimeError(
                f"other processes share the keeper's process namespace (pid {found[0]}): "
                "run it in a container of its own, or set KEEPER_TRIPWIRE=off"
            )

    def _newest_id(self) -> int:
        """The id the kernel gave out last in this namespace."""
        return int((self._proc / "loadavg").read_text().split()[4])

    def _own_threads(self) -> set[int]:
        """The ids of this process's threads."""
        return {int(name) for name in os.listdir(self._proc / "self" / "task")}

    def _parent(self, pid: int) -> int:
        """The parent of a process, 0 at the top of the namespace."""
        stat = (self._proc / str(pid) / "stat").read_text()
        return int(stat.rsplit(")", 1)[1].split()[1])

    def strangers(self) -> list[int]:
        """Processes that are neither this one nor one it descends from."""
        own, pid = set(), os.getpid()
        while pid:
            own.add(pid)
            pid = self._parent(pid)
        return sorted(
            int(name) for name in os.listdir(self._proc) if name.isdigit() and int(name) not in own
        )

    def look(self) -> str | None:
        """Why to exit, or None."""
        newest = self._newest_id()
        if newest == self._newest:
            return None
        threads = self._own_threads()
        started = threads - self._threads
        unexplained = newest - self._newest - len(started)
        self._newest, self._threads = newest, threads
        if found := self.strangers():
            return f"process {found[0]} appeared in the keeper's container"
        if unexplained:
            return "a process ran in the keeper's container and is gone again"
        return None

    async def watch(self) -> None:
        """Look until there is a reason, say it in one line, and exit with every key."""
        while True:
            await asyncio.sleep(LOOK_EVERY)
            if reason := self.look():
                say(f"keeper exits and forgets every key: {reason}")
                os._exit(EXIT_STATUS)

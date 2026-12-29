"""
Says so in the log when a process this server did not start appears in its
container: a shell opened there, a debug container attached to it. The server
goes on -- the key service, which holds everybody's keys, is the one that ends
itself -- so this is a trace for whoever reads the log, not a lock. A process
that comes and goes between two looks is missed.
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

_LOOK_EVERY_SECONDS = 1.0


def strangers(proc: Path, own_pid: int) -> dict[int, str]:
    """Processes that are neither this one, nor above it, nor started by it or
    by one it started: process id -> the name of its program."""
    parents: dict[int, int] = {}
    names: dict[int, str] = {}
    for entry in os.listdir(proc):
        if not entry.isdigit():
            continue
        try:
            stat = (proc / entry / "stat").read_text()
        except OSError:
            continue  # It ended while this was looking.
        # "pid (name) state parent ...", and a name may hold anything.
        head, _, rest = stat.rpartition(")")
        parents[int(entry)] = int(rest.split()[1])
        names[int(entry)] = head.partition("(")[2]

    def line_of(pid: int) -> set[int]:
        line: set[int] = set()
        while pid in parents and pid not in line:
            line.add(pid)
            pid = parents[pid]
        return line

    above = line_of(own_pid)
    return {
        pid: name for pid, name in names.items()
        if pid not in above and own_pid not in line_of(pid)
    }


async def watch_for_strangers(proc: Path = Path("/proc")) -> None:
    """Look every second until cancelled. Where other processes are there from
    the start, the server has no container of its own and nothing is watched."""
    own_pid = os.getpid()
    if strangers(proc, own_pid):
        logger.info("Not watching for foreign processes: the server shares its process list")
        return
    known: set[int] = set()
    seen = 0
    while True:
        await asyncio.sleep(_LOOK_EVERY_SECONDS)
        found = strangers(proc, own_pid)
        for pid in found.keys() - known:
            seen += 1
            logger.warning(
                "A process this server did not start is in its container",
                extra={"pid": pid, "command": found[pid], "count": seen},
            )
        known = set(found)

"""
The search files' writer in a process of its own, so that a test can kill it.

`start` hands it the keys over its standard input, as pickled test keys; it
runs the writer's own loop, told of changes by PostIMAP's NOTIFY as in a
running server, until it is killed.
"""

from __future__ import annotations

import asyncio
import pickle
import subprocess
import sys
import uuid
from pathlib import Path
from typing import NamedTuple, cast

from mail_verdict.config.loader import DatabaseConfig
from mail_verdict.database.connection import init_database
from mail_verdict.postimap.listener import PostimapListener, parse_dsn_from_sqlalchemy_url
from mail_verdict.seal.keys import Unlocked, Vault, set_unlocked
from mail_verdict.search.writer import SearchFileWriter
from mail_verdict.settings.service import SettingsService
from tests.helpers.search_files import SemanticSettings


class Task(NamedTuple):
    """What the process is to do."""

    database_url: str
    directory: Path
    lock_key: int
    user_id: uuid.UUID
    vault: Vault
    model: str


def start(task: Task) -> subprocess.Popen[bytes]:
    """Run a writer for one person until the caller kills it."""
    process = subprocess.Popen(
        [sys.executable, "-m", "tests.helpers.writer_process"], stdin=subprocess.PIPE,
    )
    assert process.stdin is not None
    process.stdin.write(pickle.dumps(task))
    process.stdin.close()
    return process


async def _run(task: Task) -> None:
    db = await init_database(DatabaseConfig(
        url=task.database_url, pool_size=3, max_overflow=0, reserved_for_requests=0,
    ))
    held = Unlocked()
    set_unlocked(held)
    settings = SemanticSettings()
    settings.semantic |= {"model": task.model, "active_model": None}
    writer = SearchFileWriter(
        db, task.directory, task.lock_key, cast(SettingsService, settings), prune_models=True,
    )
    held.hold(task.user_id, task.vault)
    held.set_ready(task.user_id)
    listener = PostimapListener(parse_dsn_from_sqlalchemy_url(task.database_url))
    listener.add_handler(writer.on_change)
    await listener.start()
    await writer.start()
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(_run(pickle.loads(sys.stdin.buffer.read())))

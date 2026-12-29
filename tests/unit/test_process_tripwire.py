"""Which processes in the server's container count as foreign, and that the
server says so and goes on."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

import pytest

from mail_verdict.processes import tripwire

pytestmark = pytest.mark.unit


def _process(proc: Path, pid: int, parent: int, name: str = "python") -> None:
    (proc / str(pid)).mkdir()
    (proc / str(pid) / "stat").write_text(f"{pid} ({name}) S {parent} 1 1 0")


def test_what_the_server_started_is_its_own_and_an_opened_shell_is_not(tmp_path: Path) -> None:
    _process(tmp_path, 1, 0, "tini")
    _process(tmp_path, 7, 1)
    _process(tmp_path, 20, 7)
    _process(tmp_path, 21, 20, "tesseract")
    assert tripwire.strangers(tmp_path, 7) == {}
    # Opened from outside: its parent is not in the container. The name is the
    # program's to choose, brackets included.
    _process(tmp_path, 40, 0, "sh) S 7 (")
    _process(tmp_path, 41, 40, "curl")
    assert tripwire.strangers(tmp_path, 7) == {40: "sh) S 7 (", 41: "curl"}


@pytest.mark.asyncio
async def test_a_foreign_process_is_logged_once_and_the_watch_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(tripwire, "_LOOK_EVERY_SECONDS", 0.01)
    monkeypatch.setattr(tripwire.logger, "disabled", False)
    _process(tmp_path, os.getpid(), 0)
    with caplog.at_level(logging.INFO, logger=tripwire.logger.name):
        watch = asyncio.create_task(tripwire.watch_for_strangers(tmp_path))
        await asyncio.sleep(0)  # Its look at the start, which finds nobody.
        for pid in (900_001, 900_002, 900_003):
            _process(tmp_path, pid, 0, "sh")
            async with asyncio.timeout(5):
                while not any(getattr(r, "pid", None) == pid for r in caplog.records):
                    await asyncio.sleep(0.01)
        assert not watch.done()
        watch.cancel()
    assert [r.pid for r in caplog.records] == [900_001, 900_002, 900_003]  # type: ignore[attr-defined]

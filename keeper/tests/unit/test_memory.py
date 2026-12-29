"""Secret memory and the settings of the process around it."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from world import Copies

from mail_verdict_keeper.memory import Arena, wipe

STARTS_WITH_LIMIT = """
import resource, sys
resource.setrlimit(resource.RLIMIT_MEMLOCK, (int(sys.argv[1]), int(sys.argv[1])))
from mail_verdict_keeper.memory import Arena
arena = Arena(4096)
arena.take(32).fill_random()
print("started with", arena.kind)
"""
NEEDS = "the secret region needs 131072 bytes of locked memory"


def start_with_limit(limit: int) -> subprocess.CompletedProcess[str]:
    """A process that makes a keeper's secret region under a locked-memory limit."""
    command = [sys.executable, "-c", STARTS_WITH_LIMIT, str(limit)]
    return subprocess.run(command, capture_output=True, text=True, check=False)


def test_a_locked_memory_limit_that_is_too_small_stops_the_start_with_a_message() -> None:
    short = start_with_limit(65536)

    assert short.returncode == 1, "an exception, not a signal from the first touched page"
    assert NEEDS in short.stderr


def test_secret_memory_held_by_the_users_other_processes_counts_against_the_limit() -> None:
    held = Arena(128)
    assert held.kind == "memfd_secret", "this test needs a kernel with memfd_secret"

    short = start_with_limit(131072)

    assert short.returncode == 1, "an exception, not a signal from the first touched page"
    assert NEEDS in short.stderr


def test_a_full_region_raises_and_a_dropped_secret_gives_its_room_back_zeroed() -> None:
    arena = Arena(2)
    first, second = arena.take(32), arena.take(32)
    first.fill_random()
    with pytest.raises(MemoryError):
        arena.take(32)

    first.drop()

    again = arena.take(32)
    assert bytes(again.view) == bytes(32)
    assert second.size == 32


def test_a_librarys_result_is_overwritten_where_it_lies() -> None:
    data = bytes(range(1, 40))
    wipe(data)
    assert data == bytes(39)


def test_a_running_keeper_leaves_no_core_and_cannot_be_read_by_its_own_user(
    tmp_path: Path,
) -> None:
    copies = Copies(tmp_path, [55620])
    try:
        copies.start()
        pid = copies.pid(0)

        limits = Path(f"/proc/{pid}/limits").read_text()
        core = next(line for line in limits.splitlines() if line.startswith("Max core file size"))
        assert core.split()[4:6] == ["0", "0"]
        with pytest.raises(PermissionError):
            Path(f"/proc/{pid}/mem").open("rb")
    finally:
        copies.stop()


def test_a_keeper_does_not_start_with_remote_debugging_possible(tmp_path: Path) -> None:
    copies = Copies(tmp_path, [55620])
    try:
        with pytest.raises(AssertionError, match="exited with 1"):
            copies.start(PYTHON_DISABLE_REMOTE_DEBUG=None)
    finally:
        copies.stop()

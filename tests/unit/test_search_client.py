"""Asking the search processes over their socket files: one that is just
starting is waited for, one that fails is not."""

from __future__ import annotations

import asyncio
import time
import uuid
from pathlib import Path
from typing import Any

import pytest

from mail_verdict.auth.scope import Scope
from mail_verdict.processes import search
from mail_verdict.seal.codec import SealKey
from mail_verdict.seal.keys import KeySet, Unlocked, Vault, set_unlocked

_USER = uuid.uuid4()


@pytest.fixture(autouse=True)
def _unlocked() -> Any:
    held = Unlocked()
    held.hold(_USER, Vault(KeySet(SealKey.generate()), {}, b"\x01" * 32))
    set_unlocked(held)
    yield
    set_unlocked(Unlocked())


def _scope() -> Scope:
    return Scope(user_id=_USER, is_admin=False)


async def _echo(_scope: Scope, arguments: dict[str, Any]) -> dict[str, Any]:
    return arguments


async def _fails(_scope: Scope, _arguments: dict[str, Any]) -> dict[str, Any]:
    raise RuntimeError("broken")


@pytest.mark.asyncio
async def test_a_question_waits_for_a_process_that_is_just_starting(tmp_path: Path) -> None:
    path = str(tmp_path / "s")
    client = search.SearchClient([path])
    question = asyncio.create_task(client.ask(_scope(), "echo", word="x"))
    await asyncio.sleep(0.3)
    server = search.SearchServer({"echo": _echo}, path)
    await server.start()
    try:
        assert await question == {"word": "x"}
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_a_failing_search_is_reported_at_once_and_a_dead_server_in_the_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = str(tmp_path / "s")
    server = search.SearchServer({"fails": _fails}, path)
    await server.start()
    started = time.monotonic()
    with pytest.raises(search.SearchUnavailable):
        await search.SearchClient([path]).ask(_scope(), "fails")
    assert time.monotonic() - started < 5
    await server.stop()

    monkeypatch.setattr(search, "_STARTING_SECONDS", 0.2)
    with pytest.raises(search.SearchUnavailable):
        await search.SearchClient([str(tmp_path / "nobody")]).ask(_scope(), "fails")

"""A search process whose socket cannot be opened is said so when the server
starts, not left to end again and again."""

from __future__ import annotations

import logging
import tempfile
from pathlib import Path

import pytest

from mail_verdict.processes.children import Children


@pytest.mark.asyncio
async def test_a_folder_too_deep_for_a_socket_stops_the_start_and_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    deep = tmp_path / ("d" * 90)
    deep.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(deep))

    with caplog.at_level(logging.ERROR), pytest.raises(RuntimeError, match="TMPDIR"):
        await Children().start()

    assert "socket" in caplog.text and list(deep.iterdir()) == []

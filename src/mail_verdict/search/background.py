"""The search files' writer and the operations that read them."""

from __future__ import annotations

from pathlib import Path

from mail_verdict.background.registry import Background
from mail_verdict.search.lookup import Lookup
from mail_verdict.search.writer import SearchFileWriter

_WRITER_LOCK_KEY = 761_036_900


def register(background: Background) -> None:
    """Plug search in."""
    directory = Path(background.services.config.search.directory)
    writer = SearchFileWriter(background.services.db, directory, _WRITER_LOCK_KEY)
    background.service(writer, process="writer")
    background.on_change(writer.nudge, process="writer")
    background.search_operation("words", Lookup(directory).words)

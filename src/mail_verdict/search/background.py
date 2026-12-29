"""The search files' writer, the embedding queue that fills them with vectors,
and the operations that read them."""

from __future__ import annotations

from pathlib import Path

from mail_verdict.background.registry import Background
from mail_verdict.embeddings.worker import register_embeddings
from mail_verdict.search.lookup import Lookup
from mail_verdict.search.writer import SearchFileWriter

_WRITER_LOCK_KEY = 761_040_000


def register(background: Background) -> None:
    """Plug search in."""
    services, config = background.services, background.services.config.search
    directory = Path(config.directory)
    writer = SearchFileWriter(
        services.db, directory, _WRITER_LOCK_KEY, services.settings,
        prune_models=config.prune_superseded_models,
    )
    background.service(writer, process="writer")
    background.on_change(writer.on_change, process="writer")
    register_embeddings(
        services.queues, services.db, services.credentials, services.settings,
        written=writer.vector_written, runs_here=background.process == "writer",
    )
    if background.process == "search":
        Lookup(directory).register(background)

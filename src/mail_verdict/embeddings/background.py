"""The embedding queue. A message is embedded first and enters the pipeline
afterwards, so both have to run for anything to move."""

from __future__ import annotations

from mail_verdict.background.registry import Background
from mail_verdict.embeddings.worker import register_embeddings


def register(background: Background) -> None:
    """Plug embeddings in."""
    services = background.services
    if background.process == "web":
        background.service(register_embeddings(
            services.queues, services.db, services.credentials, services.settings,
        ))

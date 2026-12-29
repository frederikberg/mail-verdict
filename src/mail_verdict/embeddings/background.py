"""The passes that keep the embedding queue filled. The queue itself is
registered with the search files (search/background.py), whose writer it hands
each vector to. A message is embedded first and enters the pipeline afterwards,
so both have to run for anything to move."""

from __future__ import annotations

from functools import partial

from mail_verdict.background.registry import Background
from mail_verdict.embeddings.worker import reconcile

_RECONCILE_LOCK_KEY = 761_034_223
_RECONCILE_SECONDS = 30.0


def register(background: Background) -> None:
    """Plug embeddings in."""
    services = background.services
    background.timer(
        _RECONCILE_LOCK_KEY, partial(reconcile, services.db, services.settings),
        every_seconds=_RECONCILE_SECONDS,
    )

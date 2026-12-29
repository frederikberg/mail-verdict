"""
Semantic layer: one vector per message, and search over it.

message_embeddings is the corpus and, via its status/attempts/lease
columns, its own work queue (queue/work_queue.py). embeddings/worker.py's
register_embeddings() registers that queue.
"""

from __future__ import annotations

from mail_verdict.embeddings.content import EmbeddingInput, build_embedding_input
from mail_verdict.embeddings.provider import (
    EmbeddingProvider,
    FakeEmbeddingProvider,
    OpenAIEmbeddingProvider,
    resolve_embedding_provider,
)
from mail_verdict.embeddings.repository import EmbeddingRepository, EmbeddingStatus
from mail_verdict.embeddings.search import (
    SemanticSearchResult,
    assign_tiers,
    semantic_search,
)
from mail_verdict.embeddings.worker import register_embeddings

__all__ = [
    "EmbeddingInput",
    "EmbeddingProvider",
    "EmbeddingRepository",
    "EmbeddingStatus",
    "FakeEmbeddingProvider",
    "OpenAIEmbeddingProvider",
    "SemanticSearchResult",
    "assign_tiers",
    "build_embedding_input",
    "register_embeddings",
    "resolve_embedding_provider",
    "semantic_search",
]

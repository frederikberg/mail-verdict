"""
Semantic search as one call: embed the query, find the pool, tier it.

The REST endpoint, the MCP tool and the assistant all go through here, so they
search the same way under the same limits.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from mail_verdict.embeddings.query import embed_search_query
from mail_verdict.embeddings.search import SemanticPage, semantic_search
from mail_verdict.search.client import MailFilter, ask_about_mail

if TYPE_CHECKING:
    from mail_verdict.auth.scope import Scope
    from mail_verdict.database.connection import DatabaseConnection


async def search_by_meaning(
    db: DatabaseConnection, scope: Scope, text: str, narrowed: MailFilter | None = None,
) -> tuple[str, SemanticPage]:
    """
    Search the caller's mail by the meaning of `text`.

    Returns:
        (the embedding model that served the search, tiered hits)

    Raises:
        SemanticUnavailableError: The query could not be embedded in time
        SearchUnavailable: No search process answered
    """
    held = await ask_about_mail(db, scope, "model", MailFilter())
    model, query_vector = await embed_search_query(
        scope.require_user(), text, held.answer["model"] if held.answer else None,
    )
    page = await semantic_search(db, scope, narrowed, query_vector=query_vector, model=model)
    return model, page

"""
Search API endpoint.

GET /api/search -- the caller's own mail, answered from their search file by
the search processes (search/).
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query

from mail_verdict.api.deps import current_scope
from mail_verdict.api.schemas import (
    SearchField,
    SearchResponse,
    SearchResult,
)
from mail_verdict.auth.scope import Scope
from mail_verdict.database.connection import get_db_connection
from mail_verdict.database.projection import MessageDisplay
from mail_verdict.database.repository import RowMarks, list_row_marks
from mail_verdict.processes.search import SearchUnavailable
from mail_verdict.search.client import MailFilter
from mail_verdict.search.mail import search_mail
from mail_verdict.search.words import SEARCH_FIELDS, read_cursor

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/search", tags=["search"])


def _to_search_result(
    msg: MessageDisplay, snippet: str | None, tier: int, marks: dict[uuid.UUID, RowMarks],
) -> SearchResult:
    """A search hit is a MessageSummary plus how the query matched it --
    see SearchResult's docstring for why the two are one shape."""
    is_glacier = msg.is_glacier
    return SearchResult(
        has_attachments=marks[msg.id].has_attachments,
        verdict_is_spam=marks[msg.id].verdict_is_spam,
        id=msg.id,
        account_id=msg.account_id,
        folder_id=msg.folder_id,
        thread_id=msg.thread_id,
        subject=msg.subject,
        from_addr=msg.from_addr,
        to_addrs=msg.to_addrs,
        received_at=msg.received_at,
        is_seen=msg.is_seen,
        is_flagged=msg.is_flagged,
        is_answered=msg.is_answered,
        is_draft=msg.is_draft,
        snippet=snippet,
        pending_sync=False if is_glacier else msg.imap_uid is None,
        is_truncated=msg.is_truncated,
        mirrored_at=msg.created_at,
        match_tier=tier,
        is_glacier=is_glacier,
    )


@router.get("", response_model=SearchResponse)
async def search_messages(
    q: str = Query(min_length=1),
    account_id: uuid.UUID | None = Query(default=None),
    folder_ids: list[uuid.UUID] | None = Query(
        default=None, description="Restrict to these folders; omit for no restriction",
    ),
    fields: list[SearchField] | None = Query(
        default=None, description="Which parts to search; omit for all four",
    ),
    before: uuid.UUID | None = Query(
        default=None, description="Cursor: `next_cursor` of the previous page",
    ),
    limit: int = Query(default=50, ge=1, le=200),
    # Annotated, not `= Query(default=...)` -- the tests in tests/pg call
    # this function directly rather than through the app, and a bare
    # `= Query(default=X)` default is a FastAPI descriptor object, only
    # ever resolved to X by the request-handling path. Annotated keeps the
    # real Python default (X) as the default while still attaching Query's
    # OpenAPI metadata, so a direct call that omits the parameter behaves
    # like an ordinary Python default rather than passing that descriptor
    # straight through to the repository layer.
    received_after: Annotated[
        datetime | None, Query(description="Only messages received at or after this instant"),
    ] = None,
    received_before: Annotated[
        datetime | None, Query(description="Only messages received at or before this instant"),
    ] = None,
    is_seen: Annotated[
        bool | None, Query(description="Only read (true) or only unread (false) messages"),
    ] = None,
    scope: Scope = Depends(current_scope),
) -> SearchResponse:
    """
    Search the caller's mail by its words: the ones matching best first
    (`match_tier`, search/words.py), then newest first. A first page that finds
    nothing tolerates typos in subject and sender instead.

    received_after/received_before are named distinctly from `before` (the
    pagination cursor) deliberately -- both are dates, but one bounds the
    search and the other continues it, and the two must never be confused.

    Only the caller's own accounts are searched: `account_id` narrows to one
    of them, and one that is not theirs matches nothing -- as does a
    `folder_ids` naming another account's folder.

    `catching_up` says that the search file does not hold everything yet, so
    mail can be missing from the answer.
    """
    if before is not None:
        try:
            read_cursor(before)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid cursor") from None
    db = get_db_connection()
    try:
        page = await search_mail(
            db, scope, q,
            MailFilter(account_id, folder_ids, received_after, received_before, is_seen),
            fields=fields or SEARCH_FIELDS, after=before, limit=limit,
        )
    except SearchUnavailable as exc:
        raise HTTPException(status_code=503, detail="search_unavailable") from exc
    async with db.session() as session:
        marks = await list_row_marks(session, [hit.message.id for hit in page.hits])
    return SearchResponse(
        results=[
            _to_search_result(hit.message, hit.snippet, hit.tier, marks) for hit in page.hits
        ],
        has_more=page.cursor is not None,
        next_cursor=str(page.cursor) if page.cursor else None, query=q, total=page.total,
        catching_up=page.catching_up,
    )

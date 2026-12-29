"""
Search API endpoint.

GET /api/search -- the caller's own mail, answered from their search file by
the search processes (search/).
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import replace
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
from mail_verdict.database.projection import MessageDisplay, load_display
from mail_verdict.database.repository import RowMarks, list_row_marks
from mail_verdict.processes.search import SearchUnavailable, ask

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
        default=None, description="Cursor: id of the last result in the previous page",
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
    Search the caller's mail.

    received_after/received_before are named distinctly from `before` (the
    pagination cursor) deliberately -- both are dates, but one bounds the
    search and the other continues it, and the two must never be confused.

    Only the caller's own accounts are searched: `account_id` narrows to one
    of them, and one that is not theirs matches nothing -- as does a
    `folder_ids` or `before` naming another account's folder or message.
    """
    # Words of subject and sender, newest first, one page: folders, fields,
    # dates and paging are the search files' to answer (search/lookup.py).
    reach = replace(scope, account_ids=scope.narrow(account_id))
    try:
        found = await ask(reach, "words", query=q)
    except SearchUnavailable as exc:
        raise HTTPException(status_code=503, detail="search_unavailable") from exc
    ids = [uuid.UUID(message_id) for message_id in found["ids"]][:limit]
    async with get_db_connection().session() as session:
        shown = await load_display(session, ids)
        marks = await list_row_marks(session, ids)
    results = [
        _to_search_result(shown[message_id], shown[message_id].snippet, 0, marks)
        for message_id in ids if message_id in shown
    ]
    return SearchResponse(
        results=results, has_more=False, next_cursor=None, query=q, total=len(results),
    )

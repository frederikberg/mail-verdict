"""
Search API endpoint.

POST /api/search -- the caller's own mail, answered from their search file by
the search processes (search/).
"""

from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException

from mail_verdict.api.deps import current_scope
from mail_verdict.api.recipients import recipient_names
from mail_verdict.api.schemas import (
    SearchRequest,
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
    to_names: list[str | None],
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
        to_names=to_names,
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


@router.post("", response_model=SearchResponse)
async def search_messages(
    request: SearchRequest, scope: Scope = Depends(current_scope),
) -> SearchResponse:
    """
    Search the caller's mail by its words: the ones matching best first
    (`match_tier`, search/words.py), then newest first. A first page that finds
    nothing tolerates typos in subject and sender instead.

    Only the caller's own accounts are searched: `account_id` narrows to one
    of them, and one that is not theirs matches nothing -- as does a
    `folder_ids` naming another account's folder.

    `catching_up` says that the search file does not hold everything yet, so
    mail can be missing from the answer.
    """
    if request.before is not None:
        try:
            read_cursor(request.before)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid cursor") from None
    db = get_db_connection()
    try:
        page = await search_mail(
            db, scope, request.q,
            MailFilter(
                request.account_id, request.folder_ids, request.received_after,
                request.received_before, request.is_seen,
            ),
            fields=request.fields or SEARCH_FIELDS, after=request.before, limit=request.limit,
        )
    except SearchUnavailable as exc:
        raise HTTPException(status_code=503, detail="search_unavailable") from exc
    async with db.session() as session:
        marks = await list_row_marks(session, [hit.message.id for hit in page.hits])
        names = await recipient_names(session, [hit.message for hit in page.hits])
    return SearchResponse(
        results=[
            _to_search_result(
                hit.message, hit.snippet, hit.tier, marks, names[hit.message.id],
            ) for hit in page.hits
        ],
        has_more=page.cursor is not None,
        next_cursor=str(page.cursor) if page.cursor else None, query=request.q, total=page.total,
        catching_up=page.catching_up,
    )

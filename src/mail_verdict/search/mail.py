"""Searching mail by words: the search page, the MCP tool and the assistant."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Collection, Iterable
from typing import TYPE_CHECKING, NamedTuple

from sqlalchemy import select, union_all

from mail_verdict.database.models import GlacierMessage, Message
from mail_verdict.database.projection import MessageDisplay, load_display
from mail_verdict.search.client import MailFilter, ask_about_mail
from mail_verdict.search.text import fold, snippet_of, words_of
from mail_verdict.search.words import SEARCH_FIELDS, wanted_terms, wanted_words

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from mail_verdict.auth.scope import Scope
    from mail_verdict.database.connection import DatabaseConnection


class MailHit(NamedTuple):
    """One message that matched, how well (search/words.py), and an excerpt
    around the first match."""

    message: MessageDisplay
    tier: int
    snippet: str | None


class MailPage(NamedTuple):
    """One page of hits, best first."""

    hits: list[MailHit]
    # Without paging.
    total: int
    # What the next page is asked for with; None on the last one.
    cursor: uuid.UUID | None
    # The search file does not hold everything yet: mail can be missing.
    catching_up: bool


async def search_mail(
    db: DatabaseConnection, scope: Scope, query: str, narrowed: MailFilter | None = None, *,
    fields: Collection[str] = SEARCH_FIELDS, terms: bool = False, after: uuid.UUID | None = None,
    limit: int,
) -> MailPage:
    """
    Find messages by their words.

    Args:
        db: Database connection
        scope: Whose mail
        query: What was typed
        narrowed: Which of their mail; all of it by default
        fields: Which of SEARCH_FIELDS a word may be in
        terms: Whether the query may use "a phrase", -without and OR
        after: `MailPage.cursor` of the page before
        limit: Hits on a page

    Raises:
        PersonLocked: They are locked
        SearchUnavailable: No search process answered
    """
    narrowed = narrowed or MailFilter()
    wanted = (wanted_terms if terms else wanted_words)(query)
    if not wanted:
        return MailPage([], 0, None, False)
    found = await ask_about_mail(
        db, scope, "words", narrowed, query=query, terms=terms, fields=sorted(fields),
        after=str(after) if after else None, limit=limit,
    )
    if found.answer is None:
        return MailPage([], 0, None, found.catching_up)
    tiers = {uuid.UUID(message_id): tier for message_id, tier in found.answer["hits"]}
    looked_for = [word for alternative in wanted for word in alternative.words]
    async with db.session() as session:
        shown = await load_shown(session, scope, list(tiers), narrowed)
        beginnings = {m.id: _beginning(m, fields) for m in shown}
        # What the excerpt is around is mostly in the row; only for the others
        # is the text opened.
        first = fold((words_of(looked_for[0]) or [looked_for[0]])[0])
        bodies = await _bodies(session, [
            i for i, text in beginnings.items() if first not in fold(text)
        ]) if "body" in fields else {}
    snippets = await asyncio.to_thread(
        lambda: {
            m.id: snippet_of(
                f"{beginnings[m.id]} {bodies.get(m.id) or (m.snippet if 'body' in fields else '')}",
                looked_for,
            ) for m in shown
        },
    )
    cursor = found.answer["cursor"]
    return MailPage(
        [MailHit(m, tiers[m.id], snippets[m.id]) for m in shown], found.answer["total"],
        uuid.UUID(cursor) if cursor else None, found.catching_up,
    )


async def load_shown(
    session: AsyncSession, scope: Scope, ids: Iterable[uuid.UUID], narrowed: MailFilter,
) -> list[MessageDisplay]:
    """The rows of the messages a search file named, in that order. What was
    deleted, moved away or read since the file was written is left out."""
    ids = list(ids)
    rows = await load_display(session, ids)
    folders = None if narrowed.folder_ids is None else set(narrowed.folder_ids)
    return [
        row for i in ids if (row := rows.get(i)) is not None and scope.owns_account(row.account_id)
        and (folders is None or row.folder_id in folders)
        and (narrowed.is_seen is None or row.is_seen == narrowed.is_seen)
    ]


def _beginning(message: MessageDisplay, fields: Collection[str]) -> str:
    """The parts searched, in the order an excerpt prefers them, but the text."""
    parts = {
        "subject": message.subject or "", "from": message.from_addr or "",
        "to": " ".join(message.to_addrs),
    }
    return " ".join(part for name, part in parts.items() if name in fields)


async def _bodies(session: AsyncSession, ids: list[uuid.UUID]) -> dict[uuid.UUID, str | None]:
    if not ids:
        return {}
    rows = await session.execute(union_all(
        select(Message.id, Message.body_text).where(Message.id.in_(ids)),
        select(GlacierMessage.id, GlacierMessage.body_text).where(
            GlacierMessage.id.in_(ids), GlacierMessage.visible_at.is_not(None),
        ),
    ))
    return {row.id: row.body_text for row in rows}

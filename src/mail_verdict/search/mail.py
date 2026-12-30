"""Searching mail by words: the search page, the MCP tool and the assistant."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Collection, Iterable
from typing import TYPE_CHECKING, NamedTuple

from sqlalchemy import select

from mail_verdict.core.snippet import build_snippet
from mail_verdict.database.models import GlacierMessage, Message
from mail_verdict.database.projection import MessageDisplay, load_display
from mail_verdict.search.client import MailFilter, ask_about_mail
from mail_verdict.search.rows import file_names
from mail_verdict.search.text import fold, place_of, snippet_of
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
        begins = {m.id: _without_subject(m.snippet or "", m.subject or "") for m in shown}
        # The text is opened only where what was looked for is nowhere to be
        # seen yet: not in its beginning, and not on the row.
        unseen = [
            m.id for m in shown if not any(
                place_of(looked_for[0], fold(text))
                for text in (begins[m.id], _on_the_row(m, fields))
            )
        ] if "body" in fields else []
        bodies = await _bodies(session, unseen) if unseen else {}
        files = await file_names(session, unseen) if unseen else {}
    snippets = await asyncio.to_thread(
        lambda: {
            m.id: snippet_of(begins[m.id], looked_for) if m.id not in unseen else _excerpt(
                bodies.get(m.id), files.get(m.id, []), m.subject or "", looked_for,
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


def _on_the_row(message: MessageDisplay, fields: Collection[str]) -> str:
    """The parts searched that a result shows without any excerpt."""
    parts = {
        "subject": message.subject or "", "from": message.from_addr or "",
        "to": " ".join([*message.to_addrs, *message.recipient_names.values()]),
    }
    return " ".join(part for name, part in parts.items() if name in fields)


def _without_subject(written: str, subject: str) -> str:
    """A text without the subject it opens with as a heading."""
    if subject and fold(written).startswith(fold(subject)):
        return written[len(subject):].lstrip(" -:|.")
    return written


def _excerpt(body: str | None, files: list[str], subject: str, looked_for: list[str]) -> str | None:
    """An excerpt of what somebody wrote, without the header lines of quoted
    mail: around the word looked for, else the name of the attached file that
    holds it, else the beginning."""
    written = _without_subject(build_snippet(body, len(body or "")) or "", subject)
    named = " ".join(files)
    for text in (written, named):
        if any(place_of(word, fold(text)) for word in looked_for):
            return snippet_of(text, looked_for)
    return snippet_of(written, looked_for)


async def _bodies(session: AsyncSession, ids: list[uuid.UUID]) -> dict[uuid.UUID, str | None]:
    if not ids:
        return {}
    bodies: dict[uuid.UUID, str | None] = {}
    for table in (Message, GlacierMessage):
        rows = await session.execute(select(table.id, table.body_text).where(table.id.in_(ids)))
        bodies |= {row.id: row.body_text for row in rows}
    return bodies

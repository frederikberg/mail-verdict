"""
Who a person has written with, offered while they type a recipient.

Counting per address needs addresses that can be compared, which the database
cannot do: they are in the person's search file (search/), filled by its
writer with `harvest.sightings`.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import select

from mail_verdict.database.models import Account, Identity
from mail_verdict.processes.search import SearchUnavailable
from mail_verdict.search.client import ask_about_people

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from mail_verdict.auth.scope import Scope
    from mail_verdict.database.connection import DatabaseConnection


async def own_addresses(session: AsyncSession, scope: Scope) -> set[str]:
    """The caller's own addresses, lower-case: every identity's and every
    mail account's sign-in -- never offered as someone to mail."""
    identities = await session.scalars(
        select(Identity.email).where(scope.account_filter(Identity.account_id))
    )
    accounts = await session.scalars(select(Account).where(scope.account_filter(Account.id)))
    return {email.lower() for email in identities} | {
        account.imap_user.lower() for account in accounts
    }


@dataclass(frozen=True)
class Suggestion:
    """One correspondent offered for a typed fragment, across the
    caller's accounts."""

    address: str
    name: str | None
    sent_count: int
    received_count: int
    last_at: datetime | None


async def suggest(
    db: DatabaseConnection, scope: Scope, query: str, *, exclude: Iterable[str], limit: int,
) -> list[Suggestion]:
    """
    Correspondents of the caller's mail accounts whose address or name
    contains `query`, never one of the caller's own addresses.

    Ranked: a match at the start of the address or of a word of the name
    first, then anyone mail was ever sent to, then by the last exchange.

    Args:
        db: Database connection
        scope: The caller's scope; only its mail accounts are read
        query: The typed fragment
        exclude: Addresses the caller already has as suggestions
        limit: Most suggestions returned

    Returns:
        The suggestions, best first; none when no search process answers
    """
    if not scope.account_ids:
        return []
    async with db.session() as session:
        own = await own_addresses(session, scope)
    try:
        found = await ask_about_people(
            db, scope, "correspondents", query=query, limit=limit,
            exclude=sorted(own | {address.lower() for address in exclude}),
        )
    except SearchUnavailable:
        return []
    return [
        Suggestion(address, name, sent, received, at and datetime.fromtimestamp(at, UTC))
        for address, name, sent, received, at in (found.answer["people"] if found.answer else [])
    ]


async def written_to(
    db: DatabaseConnection, scope: Scope, addresses: Collection[str],
) -> set[str]:
    """Those of `addresses`, lower-case, that the caller has ever sent mail
    to. One can be missing, never one too many: while the search file is still
    being filled, and all of them when no search process answers."""
    if not scope.account_ids or not addresses:
        return set()
    try:
        found = await ask_about_people(db, scope, "written_to", addresses=sorted(addresses))
    except SearchUnavailable:
        return set()
    return set(found.answer["addresses"]) if found.answer else set()

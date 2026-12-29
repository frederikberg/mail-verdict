"""
Who a person has written with, offered while they type a recipient.

Counting per address needs addresses that can be compared, which the database
cannot do: they belong in the person's search file (search/), filled by its
writer with `harvest.sightings` and asked through a search operation.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import select

from mail_verdict.database.models import Account, Identity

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

    The search file does not hold them yet, so nobody is offered.
    """
    return []


async def last_exchanged(
    db: DatabaseConnection, scope: Scope, addresses: Collection[str],
) -> dict[str, datetime]:
    """
    When the caller's mail accounts last sent mail to or received mail from
    each of these addresses (lower-case); one never written with, or the
    caller's own, has no entry.

    The search file does not hold them yet, so none has one.
    """
    return {}

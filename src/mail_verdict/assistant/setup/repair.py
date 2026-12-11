"""
Repairing an account in error: what is wrong with it, and the servers a
new password for it is tested against.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import select

from mail_verdict.auth.ownership import account_display_name
from mail_verdict.database.models import Account, DavAccount, SyncState

if TYPE_CHECKING:
    from mail_verdict.database.connection import DatabaseConnection


@dataclass(frozen=True)
class AccountHealth:
    """What a person's account looks like to someone repairing it.

    Attributes:
        name: Its display name
        kind: `mail` or `dav`
        host: The incoming server, or the DAV address
        user: The name it signs in with
        state: PostIMAP's state
        error: PostIMAP's error text, if any
        ever_connected: Whether it has signed in and finished a pass
            before (mail only; a DAV account that was active once)
        port: The incoming server's port, for mail
        smtp_host: The outgoing server, for mail
        smtp_port: Its port
        smtp_user: The name it signs in to the outgoing server with; None
            when it sends without signing in
    """

    name: str
    kind: str
    host: str
    user: str
    state: str
    error: str | None
    ever_connected: bool
    port: int | None = None
    smtp_host: str | None = None
    smtp_port: int | None = None
    smtp_user: str | None = None


async def mail_health(db: DatabaseConnection, account_id: uuid.UUID) -> AccountHealth | None:
    """A mail account's health, or None if it does not exist."""
    async with db.session() as session:
        row = (
            await session.execute(
                select(
                    Account.name, Account.imap_host, Account.imap_port, Account.imap_user,
                    Account.smtp_host, Account.smtp_port, Account.smtp_user, Account.state,
                    Account.state_error, SyncState.last_full_sync, SyncState.last_error,
                )
                .outerjoin(SyncState, SyncState.account_id == Account.id)
                .where(Account.id == account_id)
            )
        ).one_or_none()
    if row is None:
        return None
    return AccountHealth(
        name=account_display_name(row.name), kind="mail", host=row.imap_host,
        user=row.imap_user, state=row.state, error=row.state_error or row.last_error,
        ever_connected=row.last_full_sync is not None, port=row.imap_port,
        smtp_host=row.smtp_host, smtp_port=row.smtp_port, smtp_user=row.smtp_user,
    )


async def dav_health(db: DatabaseConnection, dav_account_id: uuid.UUID) -> AccountHealth | None:
    """A DAV account's health, or None if it does not exist."""
    async with db.session() as session:
        row = (
            await session.execute(
                select(
                    DavAccount.name, DavAccount.url, DavAccount.username, DavAccount.state,
                    DavAccount.state_error, DavAccount.last_polled_at,
                ).where(DavAccount.id == dav_account_id)
            )
        ).one_or_none()
    if row is None:
        return None
    return AccountHealth(
        name=account_display_name(row.name), kind="dav", host=row.url, user=row.username,
        state=row.state, error=row.state_error, ever_connected=row.last_polled_at is not None,
    )

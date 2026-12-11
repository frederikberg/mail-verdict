"""
Repairing an account in error: what is wrong with it, and whether a new
password works.

A new password is written into the existing account and its sync
restarted (assistant/setup/apply.py). Its `capabilities` are already set
from earlier, so the sign-in shows differently than on a trial account:

- Mail: PostIMAP rewrites `sync_state` after every folder of a start that
  signed in, with `last_error` cleared, and after a failed start with
  `last_error` set.
- DAV: a start that signed in writes `last_polled_at` once it has read
  every collection; a failed one turns the account `error`. The restart
  itself rewrites the account row (`is_active` off and on), so an `error`
  counts only when written after the restart.

Only PostIMAP's writes after the restart count; `_RestartWatch` says how a
failure is told from one left over from before it.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import func, select

from mail_verdict.assistant.setup.trial import SIGN_IN_WAIT_SECONDS, SignIn, wait_for_sign_in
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
        smtp_host: The outgoing server, for mail
    """

    name: str
    kind: str
    host: str
    user: str
    state: str
    error: str | None
    ever_connected: bool
    smtp_host: str | None = None


async def mail_health(db: DatabaseConnection, account_id: uuid.UUID) -> AccountHealth | None:
    """A mail account's health, or None if it does not exist."""
    async with db.session() as session:
        row = (
            await session.execute(
                select(
                    Account.name, Account.imap_host, Account.imap_user, Account.smtp_host,
                    Account.state, Account.state_error, SyncState.last_full_sync,
                    SyncState.last_error,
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
        ever_connected=row.last_full_sync is not None, smtp_host=row.smtp_host,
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


async def database_now(db: DatabaseConnection) -> datetime:
    """The database's clock, which PostIMAP's own timestamps follow."""
    async with db.session() as session:
        now = await session.scalar(select(func.clock_timestamp()))
    assert isinstance(now, datetime)
    return now


class _RestartWatch:
    """The outcome of a restart, from PostIMAP's writes after it.

    A clean write after `since` is a sign-in. A failure is believed once a
    second failure follows it after `restarted`, or when the wait runs out
    with one seen: the first failure can be stale, written by a start that
    was already under way with the old password -- PostIMAP from 1.12
    restarts an account itself when its password changes, before the
    restart asked for here -- and a start that signed in follows it within
    seconds.
    """

    def __init__(self, since: datetime, restarted: datetime) -> None:
        self.since = since
        self.restarted = restarted
        self.failures: dict[datetime, str | None] = {}

    def saw(self, written_at: datetime, error: str | None, failed: bool) -> SignIn | None:
        """Take one observation; the outcome once it is clear."""
        if written_at > self.since and not failed:
            return SignIn(signed_in=True)
        if failed and written_at > self.restarted:
            self.failures[written_at] = error
            if len(self.failures) >= 2:
                return SignIn(signed_in=False, error=error)
        return None

    def at_deadline(self, outcome: SignIn) -> SignIn:
        """A timeout, or the failure seen before it."""
        if outcome.timed_out and self.failures:
            return SignIn(signed_in=False, error=list(self.failures.values())[-1])
        return outcome


async def watch_mail_restart(
    db: DatabaseConnection, account_id: uuid.UUID, since: datetime, restarted: datetime, *,
    wait_seconds: float = SIGN_IN_WAIT_SECONDS,
) -> SignIn:
    """Wait until a restarted mail account has signed in or failed to."""
    watch = _RestartWatch(since, restarted)

    async def check() -> SignIn | None:
        async with db.session() as session:
            row = (
                await session.execute(
                    select(SyncState.updated_at, SyncState.last_error)
                    .where(SyncState.account_id == account_id)
                )
            ).one_or_none()
        if row is None:
            return None
        return watch.saw(row.updated_at, row.last_error, failed=bool(row.last_error))

    return watch.at_deadline(await wait_for_sign_in(check, wait_seconds))


async def watch_dav_restart(
    db: DatabaseConnection, dav_account_id: uuid.UUID, since: datetime, restarted: datetime, *,
    wait_seconds: float = SIGN_IN_WAIT_SECONDS,
) -> SignIn:
    """Wait until a restarted DAV account has signed in or failed to."""
    watch = _RestartWatch(since, restarted)

    async def check() -> SignIn | None:
        async with db.session() as session:
            row = (
                await session.execute(
                    select(
                        DavAccount.state, DavAccount.state_error, DavAccount.updated_at,
                        DavAccount.last_polled_at,
                    ).where(DavAccount.id == dav_account_id)
                )
            ).one_or_none()
        if row is None:
            return SignIn(signed_in=False, error="The account is gone.")
        if row.last_polled_at is not None:
            signed_in = watch.saw(row.last_polled_at, None, failed=False)
            if signed_in is not None:
                return signed_in
        if row.state == "error":
            return watch.saw(row.updated_at, row.state_error, failed=True)
        return None

    return watch.at_deadline(await wait_for_sign_in(check, wait_seconds))

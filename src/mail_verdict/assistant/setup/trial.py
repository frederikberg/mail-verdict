"""
Testing a sign-in through a trial account.

PostIMAP has no way to try credentials short of an account, so a test
inserts one (assistant/setup/apply.py) with no owner row and a row in
assistant_trial_accounts. No scope covers an account without an owner, so
no list, stream, alert or pipeline run of any user shows it; the admin's
account lists and the ownerless-account alert skip trial accounts by name.

What PostIMAP does with a new account, as observed against its test image:

- Mail: `state` turns `syncing` at once. It writes `capabilities` right
  after the IMAP sign-in succeeded and inserts the folders straight after;
  `active` follows only once every folder's first sync is done, which for
  a real mailbox can take hours. A refused sign-in or an unreachable server
  turns the account `error` with the error's message in `state_error`
  within a second or two, raises `sync_state.error_count`, and then
  alternates between `syncing` and `error` while PostIMAP retries.
- DAV: it writes `principal_url` once it has signed in and found the
  principal; failures look as on the mail side.

So "signed in" is `capabilities` (mail) or `principal_url` (DAV) being set,
and "refused" is an error reported while it is not. A server that answers
nothing leaves the account `syncing` until PostIMAP's own connection
timeout; the test gives up earlier (SIGN_IN_WAIT_SECONDS) and calls that a
timeout.

A test that passes gives the account to its user (`adopt_*`); one that
fails deletes it (`discard`). A trial row older than TRIAL_MAX_AGE belongs
to a test that never finished -- the process stopped mid-test -- and
`clean_up_once` deletes its account.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from sqlalchemy import Integer, Uuid, delete, func, or_, select

from mail_verdict.api.accounts import unset_orders_models
from mail_verdict.api.events import get_event_ring
from mail_verdict.assistant.setup import chat
from mail_verdict.auth.ownership import set_account_owner, set_dav_account_owner
from mail_verdict.database.models import (
    Account,
    AccountPrefs,
    AssistantItem,
    AssistantTrialAccount,
    DavAccount,
    DavCollection,
    Folder,
    SyncState,
)
from mail_verdict.postimap.actions import delete_account, delete_dav_account

if TYPE_CHECKING:
    from mail_verdict.database.connection import DatabaseConnection

logger = logging.getLogger(__name__)

SIGN_IN_WAIT_SECONDS = 45.0
# A test waits at most SIGN_IN_WAIT_SECONDS; a trial row far older than that
# was left by a process that stopped mid-test.
TRIAL_MAX_AGE = timedelta(minutes=10)
_POLL_SECONDS = 0.5
# After the sign-in, how long to wait for what it found to be written.
_FOUND_WAIT_SECONDS = 5.0


@dataclass(frozen=True)
class SignIn:
    """How a sign-in test ended.

    Attributes:
        signed_in: The server accepted the sign-in
        error: What PostIMAP reported when it did not
        timed_out: Neither happened within the wait
    """

    signed_in: bool
    error: str | None = None
    timed_out: bool = False


async def wait_for_sign_in(check: Any, wait_seconds: float) -> SignIn:
    deadline = time.monotonic() + wait_seconds
    while True:
        outcome: SignIn | None = await check()
        if outcome is not None:
            return outcome
        if time.monotonic() >= deadline:
            return SignIn(signed_in=False, timed_out=True)
        await asyncio.sleep(_POLL_SECONDS)


async def watch_mail(
    db: DatabaseConnection, account_id: uuid.UUID, *,
    wait_seconds: float = SIGN_IN_WAIT_SECONDS,
) -> SignIn:
    """Wait until a new mail account has signed in or failed to."""

    async def check() -> SignIn | None:
        async with db.session() as session:
            row = (
                await session.execute(
                    select(
                        Account.state, Account.state_error,
                        Account.capabilities.is_not(None).label("signed_in"),
                        SyncState.error_count, SyncState.last_error,
                    )
                    .outerjoin(SyncState, SyncState.account_id == Account.id)
                    .where(Account.id == account_id)
                )
            ).one_or_none()
        if row is None:
            return SignIn(signed_in=False, error="The account is gone.")
        if row.signed_in:
            return SignIn(signed_in=True)
        if row.state == "error" or (row.error_count or 0) > 0:
            return SignIn(signed_in=False, error=row.state_error or row.last_error)
        return None

    return await wait_for_sign_in(check, wait_seconds)


async def watch_dav(
    db: DatabaseConnection, dav_account_id: uuid.UUID, *,
    wait_seconds: float = SIGN_IN_WAIT_SECONDS,
) -> SignIn:
    """Wait until a new DAV account has signed in or failed to."""

    async def check() -> SignIn | None:
        async with db.session() as session:
            row = (
                await session.execute(
                    select(
                        DavAccount.state, DavAccount.state_error, DavAccount.error_count,
                        DavAccount.principal_url.is_not(None).label("signed_in"),
                    ).where(DavAccount.id == dav_account_id)
                )
            ).one_or_none()
        if row is None:
            return SignIn(signed_in=False, error="The account is gone.")
        if row.signed_in:
            return SignIn(signed_in=True)
        if row.state == "error" or (row.error_count or 0) > 0:
            return SignIn(signed_in=False, error=row.state_error)
        return None

    return await wait_for_sign_in(check, wait_seconds)


async def folders_found(
    db: DatabaseConnection, account_id: uuid.UUID,
) -> tuple[int, int | None, int | None]:
    """How many folders a signed-in mail account has, and its first sync's
    folders done of total. Waits briefly for the folders to be written."""
    deadline = time.monotonic() + _FOUND_WAIT_SECONDS
    while True:
        async with db.session() as session:
            count = await session.scalar(
                select(func.count()).select_from(Folder).where(
                    Folder.account_id == account_id, Folder.deleted_at.is_(None),
                )
            ) or 0
            progress = (
                await session.execute(
                    select(SyncState.folders_synced, SyncState.folders_total)
                    .where(SyncState.account_id == account_id)
                )
            ).one_or_none()
        if count or time.monotonic() >= deadline:
            synced, total = (progress.folders_synced, progress.folders_total) if progress else (
                None, None,
            )
            return count, synced, total or None
        await asyncio.sleep(_POLL_SECONDS)


async def collections_found(db: DatabaseConnection, dav_account_id: uuid.UUID) -> tuple[int, int]:
    """Calendars and address books of a signed-in DAV account. Waits
    briefly for them to be written."""
    deadline = time.monotonic() + _FOUND_WAIT_SECONDS
    while True:
        async with db.session() as session:
            rows = (
                await session.execute(
                    select(DavCollection.kind, func.count())
                    .where(
                        DavCollection.account_id == dav_account_id,
                        DavCollection.deleted_at.is_(None),
                    )
                    .group_by(DavCollection.kind)
                )
            ).all()
        counts = {row[0]: row[1] for row in rows}
        if counts or time.monotonic() >= deadline:
            return counts.get("calendar", 0), counts.get("addressbook", 0)
        await asyncio.sleep(_POLL_SECONDS)


async def _claim(session: Any, account_id: uuid.UUID) -> AssistantTrialAccount | None:
    """Remove a trial row and return it, or None if another pass already
    did: whoever removes it decides what becomes of the account."""
    claimed: AssistantTrialAccount | None = await session.scalar(
        delete(AssistantTrialAccount)
        .where(AssistantTrialAccount.account_id == account_id)
        .returning(AssistantTrialAccount)
    )
    return claimed


async def adopt_mail(
    db: DatabaseConnection, account_id: uuid.UUID, owner: uuid.UUID, *, spam_detection: bool,
    order_bundling: bool,
) -> bool:
    """
    Give a mail account whose test passed to its user, in one transaction:
    owner row and preferences written, trial row removed. Order bundling is
    switched on only when the orders models are set, as by hand.

    Returns:
        False if the trial was already cleaned up and the account is gone
    """
    async with db.session() as session:
        if await _claim(session, account_id) is None:
            return False
        await set_account_owner(session, account_id, owner)
        session.add(AccountPrefs(
            account_id=account_id, spam_enabled=spam_detection,
            orders_enabled=order_bundling and not unset_orders_models(),
        ))
    await _announce_account(account_id, dav=False)
    return True


async def adopt_dav(db: DatabaseConnection, dav_account_id: uuid.UUID, owner: uuid.UUID) -> bool:
    """
    Give a DAV account whose test passed to its user.

    Returns:
        False if the trial was already cleaned up and the account is gone
    """
    async with db.session() as session:
        if await _claim(session, dav_account_id) is None:
            return False
        await set_dav_account_owner(session, dav_account_id, owner)
    await _announce_account(dav_account_id, dav=True)
    return True


async def _announce_account(account_id: uuid.UUID, *, dav: bool) -> None:
    """Tell the new owner's streams the account exists: PostIMAP's own
    insert event went out while nobody owned it."""
    event_ring = get_event_ring()
    if event_ring is None:
        return
    if dav:
        await event_ring.add(account_id, "calendar.account", {"dav_account_id": str(account_id)})
    else:
        await event_ring.add(account_id, "account.changed", {"id": str(account_id), "op": "insert"})


async def discard(db: DatabaseConnection, account_id: uuid.UUID) -> None:
    """Delete a trial account whose test failed, with its trial row. An
    account already adopted or cleaned up is left alone."""
    async with db.session() as session:
        claimed = await _claim(session, account_id)
        if claimed is None:
            return
        if claimed.kind == "dav":
            await delete_dav_account(session, account_id)
        else:
            await delete_account(session, account_id)


async def clean_up_once(db: DatabaseConnection) -> None:
    """Delete the accounts of trials that never finished."""
    cutoff = datetime.now(timezone.utc) - TRIAL_MAX_AGE
    async with db.session() as session:
        stale = (
            await session.execute(
                select(AssistantTrialAccount.account_id)
                .where(AssistantTrialAccount.created_at < cutoff)
            )
        ).scalars().all()
    for account_id in stale:
        await discard(db, account_id)
    if stale:
        logger.info("Removed unfinished sign-in tests", extra={"count": len(stale)})


# How long after a passed test its card keeps counting the first sync.
_PROGRESS_FOLLOW = timedelta(days=1)


async def progress_once(db: DatabaseConnection) -> None:
    """Bring the folder count of every passed mail card whose account is
    still in its first sync up to date."""
    shown_synced = AssistantItem.payload["folders_synced"].astext.cast(Integer)
    shown_total = AssistantItem.payload["folders_total"].astext.cast(Integer)
    async with db.session() as session:
        rows = (
            await session.execute(
                select(
                    AssistantItem.id, AssistantItem.chat_id, AssistantItem.payload,
                    SyncState.folders_synced, SyncState.folders_total,
                )
                .join(
                    SyncState,
                    SyncState.account_id
                    == AssistantItem.payload["account"]["id"].astext.cast(Uuid),
                )
                .where(
                    AssistantItem.kind == "connection_test",
                    AssistantItem.payload["state"].astext == "passed",
                    AssistantItem.payload["account"]["dav"].astext == "false",
                    AssistantItem.updated_at > datetime.now(timezone.utc) - _PROGRESS_FOLLOW,
                    or_(shown_total.is_(None), func.coalesce(shown_synced, -1) < shown_total),
                )
            )
        ).all()
    for row in rows:
        synced, total = row.folders_synced, row.folders_total or None
        if (synced, total) == (row.payload.get("folders_synced"), row.payload.get("folders_total")):
            continue
        await chat.writer().update_item(
            row.chat_id, row.id, {"folders_synced": synced, "folders_total": total},
        )

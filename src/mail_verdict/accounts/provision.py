"""
A new mail account, created whole: the account, its owner, its preferences
and the address it sends as, in the caller's transaction.

Every path that adds a mail account (`POST /api/accounts`, the assistant's
setup) goes through `create_mail_account`, so no account exists that cannot
send under a name for want of an identity. The address is the one given,
else the first sign-in name that is an address; the name is the one given,
else the one the owner's other addresses use most, else the owner's own
name where it reads like a person's. Without an address there is no
identity, and sending falls back to the sign-in name as before.
"""

from __future__ import annotations

import uuid
from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import select

from mail_verdict.auth.ownership import owned_account_name, set_account_owner
from mail_verdict.database.models import Account, AccountOwner, AccountPrefs, Identity, User
from mail_verdict.postimap.actions import create_account
from mail_verdict.seal.keeper import get_key_service

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True)
class NewAccount:
    """What `create_mail_account` wrote (flushed, not committed)."""

    account: Account
    prefs: AccountPrefs
    identity: Identity | None


def sending_address(given: str | None, imap_user: str, smtp_user: str | None) -> str | None:
    """The address a new account sends as: the one given, else the first
    sign-in name that is an address (outgoing first)."""
    for candidate in (given, smtp_user, imap_user):
        if candidate and "@" in candidate.strip():
            return candidate.strip()
    return None


def _reads_as_a_name(value: str | None) -> bool:
    """Whether a user's display name is a person's name rather than a
    login, an address or the placeholder an install starts with."""
    words = (value or "").split()
    return len(words) >= 2 and not any("@" in word for word in words)


async def sender_name_for(session: AsyncSession, owner: uuid.UUID) -> str | None:
    """
    The name a new account of `owner` sends under: the one the owner's other
    addresses use most (the oldest wins a tie), else the owner's own name
    where it reads like a person's.

    Args:
        session: Database session
        owner: The user the account belongs to

    Returns:
        The name, or None when nothing says what it is
    """
    names = (
        await session.scalars(
            select(Identity.display_name)
            .join(AccountOwner, AccountOwner.account_id == Identity.account_id)
            .where(AccountOwner.user_id == owner, Identity.display_name.is_not(None))
            .order_by(Identity.created_at)
        )
    ).all()
    counted = Counter(name.strip() for name in names if name and name.strip())
    if counted:
        return counted.most_common(1)[0][0]
    own = await session.scalar(select(User.display_name).where(User.id == owner))
    return own.strip() if own and _reads_as_a_name(own) else None


async def create_mail_account(
    session: AsyncSession,
    *,
    owner: uuid.UUID,
    name: str,
    imap_host: str,
    imap_port: int,
    imap_user: str,
    imap_password: str,
    smtp_host: str | None = None,
    smtp_port: int | None = None,
    smtp_user: str | None = None,
    smtp_password: str | None = None,
    is_active: bool = True,
    emoji: str | None = None,
    spam_enabled: bool = False,
    orders_enabled: bool = False,
    trash_retention_days: int | None = None,
    junk_retention_days: int | None = None,
    address: str | None = None,
    sender_name: str | None = None,
) -> NewAccount:
    """
    Create a mail account owned by `owner` with its keys, its preferences and
    default sending address. PostIMAP starts syncing it once the caller commits.
    The keeper is asked first, so `session` should hold nothing locked yet.

    Args:
        session: Database session; the caller commits
        owner: The user the account belongs to
        name: What the account is called, as the owner sees it
        imap_host, imap_port, imap_user, imap_password: The incoming
            server, as postimap/actions.py's create_account takes it
        smtp_host, smtp_port, smtp_user, smtp_password: The outgoing
            server, if it can send
        is_active: Whether PostIMAP syncs it
        emoji: The account's icon
        spam_enabled: Spam detection
        orders_enabled: Order bundling
        trash_retention_days: Days after which Trash is emptied
        junk_retention_days: Days after which Junk is emptied
        address: The address it sends as; a sign-in name when omitted
        sender_name: The name on that address; `sender_name_for` when omitted

    Returns:
        The account, its preferences and its identity (None without an
        address)

    Raises:
        PersonLocked: The owner is not unlocked
    """
    keys = await get_key_service().new_account(owner, uuid.uuid4())
    with keys.unsealed():
        account = await create_account(
            session, keys, owner=owner,
            name=owned_account_name(owner, name),
            imap_host=imap_host, imap_port=imap_port, imap_user=imap_user,
            imap_password=imap_password, smtp_host=smtp_host, smtp_port=smtp_port,
            smtp_user=smtp_user, smtp_password=smtp_password, is_active=is_active,
        )
        await set_account_owner(session, account.id, owner)
        prefs = AccountPrefs(
            account_id=account.id, user_id=owner, emoji=emoji, spam_enabled=spam_enabled,
            orders_enabled=orders_enabled, trash_retention_days=trash_retention_days,
            junk_retention_days=junk_retention_days,
        )
        session.add(prefs)

        identity = None
        email = sending_address(address, imap_user, smtp_user)
        if email is not None:
            display_name = (sender_name or "").strip() or await sender_name_for(session, owner)
            identity = Identity(
                account_id=account.id, user_id=owner, email=email, display_name=display_name,
                is_default=True,
            )
            session.add(identity)
        await session.flush()
        await session.refresh(prefs)
    return NewAccount(account=account, prefs=prefs, identity=identity)

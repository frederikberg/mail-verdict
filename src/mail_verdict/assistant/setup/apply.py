"""
Writing a chat's secrets into an account: the one place their values are
read (assistant/secrets.py `reveal`).

The values go through postimap/actions.py like every credential MailVerdict
writes. Nothing raised while they are in flight leaves this module as it
is: a database error carries the statement's parameters in its text, the
password among them, so every failure is turned into an ApplyFailed that
names what went wrong and nothing else, with the original exception
neither chained nor logged.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Literal

from mail_verdict.assistant.secrets import SecretMissing, reveal
from mail_verdict.auth.ownership import owned_account_name
from mail_verdict.database.models import AssistantTrialAccount
from mail_verdict.postimap.actions import (
    create_account,
    create_dav_account,
    force_reconnect,
    force_reconnect_dav_account,
    update_account,
    update_dav_account,
)

if TYPE_CHECKING:
    from mail_verdict.database.connection import DatabaseConnection

ApplyCode = Literal["secret_missing", "write_failed"]


class ApplyFailed(Exception):
    """A secret could not be written into an account. Carries a code and,
    for `secret_missing`, the secret's name; never a value or a database
    message."""

    def __init__(self, code: ApplyCode, secret_name: str | None = None) -> None:
        super().__init__(code if secret_name is None else f"{code}: {secret_name}")
        self.code = code
        self.secret_name = secret_name


async def _value(db: DatabaseConnection, chat_id: uuid.UUID, name: str) -> str:
    try:
        return (await reveal(db, chat_id=chat_id, name=name)).get_secret_value()
    except SecretMissing:
        raise ApplyFailed("secret_missing", name) from None


async def insert_trial_mail_account(
    db: DatabaseConnection, *, owner: uuid.UUID, chat_id: uuid.UUID, display_name: str,
    imap_host: str, imap_port: int, imap_user: str, imap_secret: str,
    smtp_host: str | None, smtp_port: int | None, smtp_user: str | None,
    smtp_secret: str | None,
) -> uuid.UUID:
    """
    Insert a mail account with no owner row, and its trial row, in one
    transaction. PostIMAP starts signing in at once.

    Returns:
        The new account's id

    Raises:
        ApplyFailed: A secret is missing, or the write failed
    """
    imap_password = await _value(db, chat_id, imap_secret)
    smtp_password = await _value(db, chat_id, smtp_secret) if smtp_secret else None
    try:
        async with db.session() as session:
            account = await create_account(
                session, name=owned_account_name(owner, display_name),
                imap_host=imap_host, imap_port=imap_port, imap_user=imap_user,
                imap_password=imap_password, smtp_host=smtp_host, smtp_port=smtp_port,
                smtp_user=smtp_user, smtp_password=smtp_password,
            )
            account_id = account.id
            session.add(AssistantTrialAccount(
                account_id=account_id, kind="mail", user_id=owner, chat_id=chat_id,
            ))
    except Exception:
        raise ApplyFailed("write_failed") from None
    return account_id


async def insert_trial_dav_account(
    db: DatabaseConnection, *, owner: uuid.UUID, chat_id: uuid.UUID, display_name: str,
    url: str, username: str, password_secret: str,
) -> uuid.UUID:
    """
    Insert a CalDAV/CardDAV account with no owner row, and its trial row,
    in one transaction.

    Returns:
        The new account's id

    Raises:
        ApplyFailed: The secret is missing, or the write failed
    """
    password = await _value(db, chat_id, password_secret)
    try:
        async with db.session() as session:
            account = await create_dav_account(
                session, name=owned_account_name(owner, display_name), url=url,
                username=username, password=password,
            )
            account_id = account.id
            session.add(AssistantTrialAccount(
                account_id=account_id, kind="dav", user_id=owner, chat_id=chat_id,
            ))
    except Exception:
        raise ApplyFailed("write_failed") from None
    return account_id


async def replace_mail_passwords(
    db: DatabaseConnection, *, chat_id: uuid.UUID, account_id: uuid.UUID,
    imap_secret: str | None, smtp_secret: str | None,
) -> None:
    """
    Write new passwords into an existing mail account and restart its sync,
    so PostIMAP signs in with them.

    Raises:
        ApplyFailed: A secret is missing, or the write failed
    """
    values: dict[str, str] = {}
    if imap_secret:
        values["imap_password"] = await _value(db, chat_id, imap_secret)
    if smtp_secret:
        values["smtp_password"] = await _value(db, chat_id, smtp_secret)
    try:
        async with db.session() as session:
            await update_account(session, account_id, **values)
        await force_reconnect(db, account_id)
    except Exception:
        raise ApplyFailed("write_failed") from None


async def replace_dav_password(
    db: DatabaseConnection, *, chat_id: uuid.UUID, dav_account_id: uuid.UUID,
    password_secret: str,
) -> None:
    """
    Write a new password into an existing DAV account and restart its sync.

    Raises:
        ApplyFailed: The secret is missing, or the write failed
    """
    password = await _value(db, chat_id, password_secret)
    try:
        async with db.session() as session:
            await update_dav_account(session, dav_account_id, password=password)
        await force_reconnect_dav_account(db, dav_account_id)
    except Exception:
        raise ApplyFailed("write_failed") from None

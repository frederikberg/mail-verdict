"""
Writing a chat's secrets into PostIMAP: the one place their values are read
(assistant/secrets.py `reveal`).

A value goes to two places, both through postimap/actions.py like every
credential MailVerdict writes: a sign-in probe, which tests it without an
account and whose row is deleted once read, and the account it was typed
for. Nothing raised while a value is in flight leaves this module as it
is: a database error carries the statement's parameters in its text, the
password among them, so every failure is turned into an ApplyFailed that
names what went wrong and nothing else, with the original exception
neither chained nor logged.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from mail_verdict.assistant.secrets import SecretMissing, reveal
from mail_verdict.assistant.setup.providers import password_for_server
from mail_verdict.auth.ownership import (
    owned_account_name,
    set_account_owner,
    set_dav_account_owner,
)
from mail_verdict.database.models import AccountPrefs
from mail_verdict.postimap.actions import (
    create_account,
    create_dav_account,
    create_sign_in_probe,
    delete_sign_in_probe,
    force_reconnect,
    force_reconnect_dav_account,
    update_account,
    update_dav_account,
)
from mail_verdict.postimap.probes import ProbeResult, wait_for_sign_in_probe

if TYPE_CHECKING:
    from mail_verdict.database.connection import DatabaseConnection

ApplyCode = Literal["secret_missing", "write_failed"]

# How long a test waits for PostIMAP to finish a probe: each half gets
# PostIMAP's probe.timeout_seconds (20 by default) and the halves run at the
# same time, so this leaves room for a probe that queued behind others.
PROBE_WAIT_SECONDS = 45.0


class ApplyFailed(Exception):
    """A secret could not be written. Carries a code and, for
    `secret_missing`, the secret's name; never a value or a database
    message."""

    def __init__(self, code: ApplyCode, secret_name: str | None = None) -> None:
        super().__init__(code if secret_name is None else f"{code}: {secret_name}")
        self.code = code
        self.secret_name = secret_name


@dataclass(frozen=True)
class MailServer:
    """One half of a mail account: where it signs in, as whom, and the
    name of the chat secret holding its password."""

    host: str
    port: int
    user: str
    secret: str


async def _value(db: DatabaseConnection, chat_id: uuid.UUID, name: str) -> str:
    try:
        return (await reveal(db, chat_id=chat_id, name=name)).get_secret_value()
    except SecretMissing:
        raise ApplyFailed("secret_missing", name) from None


async def _server_value(db: DatabaseConnection, chat_id: uuid.UUID, server: MailServer) -> str:
    """A mail server's password as that server wants it
    (providers.password_for_server)."""
    return password_for_server(server.host, await _value(db, chat_id, server.secret))


async def _half(
    db: DatabaseConnection, chat_id: uuid.UUID, server: MailServer | None,
) -> tuple[str, int, str, str] | None:
    if server is None:
        return None
    return server.host, server.port, server.user, await _server_value(db, chat_id, server)


async def _probe(
    db: DatabaseConnection, *,
    imap: tuple[str, int, str, str] | None = None,
    smtp: tuple[str, int, str, str] | None = None,
    dav: tuple[str, str, str] | None = None,
) -> ProbeResult | None:
    """Insert a probe, wait for its result and delete its row, whatever
    came of it: a row PostIMAP never claimed still holds the passwords."""
    try:
        async with db.session() as session:
            probe_id = await create_sign_in_probe(session, imap=imap, smtp=smtp, dav=dav)
    except Exception:
        raise ApplyFailed("write_failed") from None
    try:
        return await wait_for_sign_in_probe(db, probe_id, wait_seconds=PROBE_WAIT_SECONDS)
    finally:
        async with db.session() as session:
            await delete_sign_in_probe(session, probe_id)


async def probe_mail(
    db: DatabaseConnection, *, chat_id: uuid.UUID, imap: MailServer, smtp: MailServer | None,
) -> ProbeResult | None:
    """
    Test a mail account's sign-in, incoming and outgoing, without creating
    it.

    Returns:
        The result per half, or None when PostIMAP did not run the probe in
        time (nothing was tested)

    Raises:
        ApplyFailed: A secret is missing, or the probe could not be written
    """
    return await _probe(
        db, imap=await _half(db, chat_id, imap), smtp=await _half(db, chat_id, smtp),
    )


async def probe_dav(
    db: DatabaseConnection, *, chat_id: uuid.UUID, url: str, username: str, password_secret: str,
) -> ProbeResult | None:
    """
    Test a CalDAV/CardDAV sign-in without creating the account.

    Returns:
        The result, or None when PostIMAP did not run the probe in time

    Raises:
        ApplyFailed: The secret is missing, or the probe could not be written
    """
    return await _probe(db, dav=(url, username, await _value(db, chat_id, password_secret)))


async def add_mail_account(
    db: DatabaseConnection, *, owner: uuid.UUID, chat_id: uuid.UUID, display_name: str,
    imap: MailServer, smtp: MailServer | None, spam_enabled: bool, orders_enabled: bool,
) -> uuid.UUID:
    """
    Create a mail account owned by `owner`, with its preferences, in one
    transaction. PostIMAP starts syncing it at once.

    Returns:
        The new account's id

    Raises:
        ApplyFailed: A secret is missing, or the write failed
    """
    imap_password = await _server_value(db, chat_id, imap)
    smtp_password = await _server_value(db, chat_id, smtp) if smtp else None
    try:
        async with db.session() as session:
            account = await create_account(
                session, name=owned_account_name(owner, display_name),
                imap_host=imap.host, imap_port=imap.port, imap_user=imap.user,
                imap_password=imap_password,
                smtp_host=smtp.host if smtp else None, smtp_port=smtp.port if smtp else None,
                smtp_user=smtp.user if smtp else None, smtp_password=smtp_password,
            )
            account_id = account.id
            await set_account_owner(session, account_id, owner)
            session.add(AccountPrefs(
                account_id=account_id, spam_enabled=spam_enabled, orders_enabled=orders_enabled,
            ))
    except Exception:
        raise ApplyFailed("write_failed") from None
    return account_id


async def add_dav_account(
    db: DatabaseConnection, *, owner: uuid.UUID, chat_id: uuid.UUID, display_name: str,
    url: str, username: str, password_secret: str,
) -> uuid.UUID:
    """
    Create a CalDAV/CardDAV account owned by `owner`, in one transaction.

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
            await set_dav_account_owner(session, account_id, owner)
    except Exception:
        raise ApplyFailed("write_failed") from None
    return account_id


async def replace_mail_passwords(
    db: DatabaseConnection, *, chat_id: uuid.UUID, account_id: uuid.UUID,
    imap: MailServer | None, smtp: MailServer | None,
) -> None:
    """
    Write new passwords into an existing mail account and restart its sync,
    so PostIMAP signs in with them.

    Raises:
        ApplyFailed: A secret is missing, or the write failed
    """
    values: dict[str, str] = {}
    if imap:
        values["imap_password"] = await _server_value(db, chat_id, imap)
    if smtp:
        values["smtp_password"] = await _server_value(db, chat_id, smtp)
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

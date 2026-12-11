"""
What the mail tools read: mails, folders, accounts, drafts and who the person
knows. Everything goes through the caller's scope; an id that is not theirs
reads as one that does not exist.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, select

from mail_verdict.assistant.tools.base import ToolContext
from mail_verdict.assistant.tools.common import NOT_FOUND, ToolRefusal, refusing
from mail_verdict.auth.ownership import account_display_name
from mail_verdict.calendar.repository import DavObjectRepository
from mail_verdict.database.models import (
    Account,
    AccountPrefs,
    Correspondent,
    Folder,
    GlacierMessage,
    Identity,
    Message,
    Outbox,
    OutboxAttachment,
)
from mail_verdict.glacier.rows import resolve_glacier_id


@dataclass(frozen=True)
class MailRef:
    """One mail as a plan or receipt needs it: enough to name it and to
    check where it is. Never carries a body."""

    id: uuid.UUID
    account_id: uuid.UUID
    folder_id: uuid.UUID
    subject: str | None
    from_addr: str | None
    received_at: datetime | None
    is_seen: bool
    is_flagged: bool
    is_glacier: bool


_COLUMNS = (
    "id", "account_id", "folder_id", "subject", "from_addr", "received_at", "is_seen",
    "is_flagged",
)


async def load_mails(ctx: ToolContext, ids: list[uuid.UUID]) -> list[MailRef]:
    """
    The mails behind these ids, in the order given. A live mail, a glacier
    mail, or the id a mail had before it was glaciered all resolve.

    Raises:
        ToolRefusal: An id names nothing, or a mail of someone else's
    """
    found: list[MailRef] = []
    with refusing():
        async with ctx.db.session() as session:
            for mail_id in ids:
                row = (
                    await session.execute(
                        select(*(getattr(Message, c) for c in _COLUMNS)).where(
                            Message.id == mail_id, Message.expunged_at.is_(None),
                        )
                    )
                ).one_or_none()
                glacier = False
                if row is None:
                    resolved = await resolve_glacier_id(session, mail_id)
                    if resolved is not None:
                        row = (
                            await session.execute(
                                select(*(getattr(GlacierMessage, c) for c in _COLUMNS)).where(
                                    GlacierMessage.id == resolved,
                                )
                            )
                        ).one_or_none()
                        glacier = row is not None
                if row is None:
                    raise ToolRefusal(NOT_FOUND)
                ctx.scope.require_account(row.account_id)
                found.append(MailRef(**row._asdict(), is_glacier=glacier))
    return found


async def folder_names(ctx: ToolContext, folder_ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    """A folder's name as the person sees it, for each live folder and each
    glacier among these ids."""
    names: dict[uuid.UUID, str] = {}
    if not folder_ids:
        return names
    async with ctx.db.session() as session:
        rows = await session.execute(
            select(Folder.id, Folder.display_name, Folder.imap_name).where(
                Folder.id.in_(folder_ids)
            )
        )
        for folder_id, display, imap in rows:
            names[folder_id] = display or imap
        glaciers = await session.execute(
            select(AccountPrefs.glacier_folder_id).where(
                AccountPrefs.glacier_folder_id.in_(folder_ids),
            )
        )
        for (glacier_folder,) in glaciers:
            if glacier_folder is not None:
                names[glacier_folder] = "Glacier"
    return names


async def target_folder(
    ctx: ToolContext, account_id: uuid.UUID, folder_id: uuid.UUID,
) -> tuple[str, bool]:
    """A folder of this account a mail may be moved into: its name and
    whether it is the account's glacier.

    Raises:
        ToolRefusal: It does not exist, or belongs to another account
    """
    async with ctx.db.session() as session:
        live = (
            await session.execute(
                select(Folder.display_name, Folder.imap_name).where(
                    Folder.id == folder_id, Folder.account_id == account_id,
                    Folder.deleted_at.is_(None),
                )
            )
        ).one_or_none()
        if live is not None:
            return live.display_name or live.imap_name, False
        glacier = await session.scalar(
            select(AccountPrefs.account_id).where(
                AccountPrefs.glacier_folder_id == folder_id,
                AccountPrefs.account_id == account_id, AccountPrefs.glacier_enabled.is_(True),
            )
        )
    if glacier is None:
        raise ToolRefusal("That folder does not exist in the mail's account.")
    return "Glacier", True


async def account_labels(
    ctx: ToolContext, account_ids: set[uuid.UUID],
) -> dict[uuid.UUID, str]:
    """The names the person gave their accounts."""
    async with ctx.db.session() as session:
        rows = await session.execute(
            select(Account.id, Account.name).where(Account.id.in_(account_ids))
        )
        return {account_id: account_display_name(name) for account_id, name in rows}


def where_suffix(ctx: ToolContext, account_id: uuid.UUID, labels: dict[uuid.UUID, str]) -> str:
    """" in <account>" for a person with several accounts, else nothing: the
    account is named where it tells something."""
    if len(ctx.scope.account_ids) > 1 and account_id in labels:
        return f" in {labels[account_id]}"
    return ""


async def own_identities(ctx: ToolContext, account_id: uuid.UUID) -> list[Identity]:
    """The addresses an account of the caller's sends as, default first."""
    ctx.scope.require_account(account_id)
    async with ctx.db.session() as session:
        rows = await session.execute(
            select(Identity).where(Identity.account_id == account_id).order_by(
                Identity.is_default.desc(), Identity.created_at,
            )
        )
        return list(rows.scalars().all())


async def known_recipients(ctx: ToolContext, addresses: list[str]) -> dict[str, bool]:
    """Whether each address is one the person knows: in one of their address
    books, or someone they have written to from one of their accounts.
    Mail only received from an address does not make it known."""
    wanted = {a.strip().lower() for a in addresses if a.strip()}
    if not wanted:
        return {}
    async with ctx.db.session() as session:
        rows = await session.execute(
            select(func.lower(Correspondent.address)).where(
                Correspondent.account_id.in_(ctx.scope.account_ids),
                func.lower(Correspondent.address).in_(wanted), Correspondent.sent_count > 0,
            )
        )
        known = {row[0] for row in rows}
    contacts = DavObjectRepository(ctx.db)
    for address in wanted - known:
        if await contacts.find_by_email(address, ctx.scope) is not None:
            known.add(address)
    return {a: a.strip().lower() in known for a in addresses}


# --- Drafts -----------------------------------------------------------------


@dataclass(frozen=True)
class StoredDraft:
    """A draft the assistant saved, as it was stored: the outbox row it was
    written as, the message PostIMAP made of it once synced back, and what
    it carries. The row never changes, so this is exactly what a send would
    carry."""

    outbox_id: uuid.UUID
    account_id: uuid.UUID
    status: str
    error: str | None
    from_addr: str | None
    to: list[str]
    cc: list[str]
    bcc: list[str]
    subject: str
    body_text: str
    body_html: str | None
    in_reply_to: str | None
    references: list[str]
    attachments: list[tuple[str, str | None, bytes, str | None]]
    message_id: uuid.UUID | None


async def load_draft(ctx: ToolContext, draft_id: uuid.UUID) -> StoredDraft:
    """
    The draft behind an id `draft_mail` returned.

    Raises:
        ToolRefusal: It is not the caller's, not a draft, or failed to save
    """
    with refusing():
        async with ctx.db.session() as session:
            row: Outbox | None = await session.get(Outbox, draft_id)
            if row is None:
                raise ToolRefusal(NOT_FOUND)
            ctx.scope.require_account(row.account_id)
            if row.kind != "draft":
                raise ToolRefusal("That is not a draft.")
            attachments = (
                await session.execute(
                    select(OutboxAttachment).where(OutboxAttachment.outbox_id == row.id)
                )
            ).scalars().all()
            message_id = await draft_message_id(session, row)
            return StoredDraft(
                outbox_id=row.id, account_id=row.account_id, status=row.status, error=row.error,
                from_addr=row.from_addr, to=list(row.to_addrs or []), cc=list(row.cc_addrs or []),
                bcc=list(row.bcc_addrs or []), subject=row.subject or "",
                body_text=row.body_text or "", body_html=row.body_html,
                in_reply_to=row.in_reply_to, references=list(row.msg_references or []),
                attachments=[
                    (a.filename or "attachment", a.content_type, a.data or b"", a.content_id)
                    for a in attachments
                ],
                message_id=message_id,
            )


async def draft_message_id(session: Any, row: Outbox) -> uuid.UUID | None:
    """The Drafts message PostIMAP made of this outbox row, once it has been
    appended and synced back; None before that."""
    if not row.sent_message_id:
        return None
    found: uuid.UUID | None = await session.scalar(
        select(Message.id).where(
            Message.account_id == row.account_id, Message.message_id == row.sent_message_id,
            Message.is_draft.is_(True), Message.expunged_at.is_(None),
        )
    )
    return found

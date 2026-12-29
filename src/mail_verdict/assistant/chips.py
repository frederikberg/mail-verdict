"""
Chips: pointers at real things, labelled from those things.

A chip is built by loading its object through the chat owner's scope: the
label is the object's own subject, title or name, never words of the
model's. An object the scope does not cover yields no chip at all, so a
chip can never name another person's mail; one that was deleted yields a
`missing` chip where the caller wants to say so.

The model points at things in its text with markers -- `[[mail:<id>]]`,
`[[thread:<id>]]`, `[[event:<id>]]`, `[[contact:<id>]]`, `[[order:<id>]]`,
`[[folder:<id>]]`, `[[account:<id>]]`. rewrite_markers() resolves each and
replaces it with `[[chip:N]]` for the N-th chip of the item; a marker that
resolves to nothing is removed, and so is any `[[chip:N]]` the model wrote
itself.
"""

from __future__ import annotations

import re
import uuid
from typing import TYPE_CHECKING

from sqlalchemy import select

from mail_verdict.api.assistant_schemas import Chip
from mail_verdict.core.folder_names import folder_display_name, name_columns
from mail_verdict.database.envelope import Envelope
from mail_verdict.database.models import (
    Account,
    DavCollection,
    DavObject,
    Folder,
    FolderPrefs,
    GlacierMessage,
    Message,
    Order,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from mail_verdict.auth.scope import Scope
    from mail_verdict.database.connection import DatabaseConnection

MARKER = re.compile(r"\[\[(mail|thread|event|contact|order|folder|account):([0-9a-fA-F-]{36})\]\]")
_OWN_CHIP_MARKER = re.compile(r"\[\[chip:\d+\]\]")
# A marker still being written, at the end of a growing text.
_PARTIAL_MARKER = re.compile(r"\[\[[a-z]*(:[0-9a-fA-F-]*)?\]?$")
# The name the model gives a new chat at the end of its first answer.
TITLE_MARKER = re.compile(r"\s*\[\[title:([^\[\]\n]{1,80})\]\]")
_PARTIAL_TITLE = re.compile(r"\s*\[\[title:[^\[\]\n]*\]?$")


def take_title(text: str) -> tuple[str, str | None]:
    """The model's text without its title marker, and the title it named
    (the last one), if any."""
    titles = [m.group(1).strip() for m in TITLE_MARKER.finditer(text)]
    return TITLE_MARKER.sub("", text).strip(), next(
        (t for t in reversed(titles) if t), None,
    )


# What a mail chip is built from, named alike in messages and glacier_messages.
_CHIP_COLUMNS = (
    "id", "account_id", "folder_id", "envelope", "received_at", "expunged_at",
)


def _parse(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


async def mail_chip(
    session: AsyncSession, scope: Scope, message_id: uuid.UUID, *, as_thread: bool = False,
) -> Chip | None:
    """A mail (or the conversation it is in), live or in the glacier, if the
    scope covers it."""
    live = select(*(Message.__table__.c[name] for name in _CHIP_COLUMNS))
    glacier = select(*(GlacierMessage.__table__.c[name] for name in _CHIP_COLUMNS))
    row = (await session.execute(
        live.where(Message.id == message_id, scope.account_filter(Message.account_id))
        .union_all(glacier.where(
            GlacierMessage.id == message_id, GlacierMessage.visible_at.is_not(None),
            scope.account_filter(GlacierMessage.account_id),
        ))
        .limit(1)
    )).first()
    if row is None:
        return None
    envelope = Envelope.of(row.envelope)
    return Chip(
        kind="thread" if as_thread else "mail", id=str(row.id),
        label=envelope.subject or "(no subject)", detail=envelope.from_addr,
        missing=row.expunged_at is not None, account_id=row.account_id,
        folder_id=None if as_thread else row.folder_id,
        date=None if as_thread else row.received_at,
    )


async def dav_chip(session: AsyncSession, scope: Scope, object_id: uuid.UUID) -> Chip | None:
    """An event or a contact, if the scope covers it."""
    obj = (await session.execute(
        select(
            DavObject.id, DavObject.account_id, DavObject.collection_id, DavObject.kind,
            DavObject.envelope, DavObject.dtstart, DavObject.dtend, DavObject.all_day,
            DavObject.deleted_at, DavCollection.color,
        )
        .join(DavCollection, DavCollection.id == DavObject.collection_id)
        .where(DavObject.id == object_id, scope.dav_account_filter(DavObject.account_id))
    )).first()
    if obj is None:
        return None
    said = obj.envelope or {}
    if obj.kind == "addressbook":
        return Chip(
            kind="contact", id=str(obj.id), label=said.get("summary") or "(no name)",
            missing=obj.deleted_at is not None, collection_id=obj.collection_id,
            address=(said.get("emails") or [None])[0],
        )
    return Chip(
        kind="event", id=str(obj.id), label=said.get("summary") or "(no title)",
        missing=obj.deleted_at is not None, collection_id=obj.collection_id,
        starts_at=obj.dtstart, ends_at=obj.dtend, all_day=obj.all_day, color=obj.color,
    )


async def order_chip(session: AsyncSession, scope: Scope, order_id: uuid.UUID) -> Chip | None:
    """An order or ticket, if it is the scope's user's."""
    row = (await session.execute(
        select(Order.id, Order.headline)
        .where(Order.id == order_id, Order.user_id == scope.user_id)
    )).first()
    if row is None:
        return None
    return Chip(
        kind="order", id=str(row.id), label=row.headline.get("subject", ""),
        detail=row.headline.get("merchant", ""),
    )


async def folder_chip(session: AsyncSession, scope: Scope, folder_id: uuid.UUID) -> Chip | None:
    """A mail folder, if the scope covers it."""
    row = (await session.execute(
        select(Folder.id, Folder.account_id, Folder.imap_name, Folder.deleted_at,
               *name_columns())
        .outerjoin(FolderPrefs, FolderPrefs.folder_id == Folder.id)
        .where(Folder.id == folder_id, scope.account_filter(Folder.account_id))
    )).first()
    if row is None:
        return None
    return Chip(
        kind="folder", id=str(row.id),
        label=folder_display_name(row.shown_name, row.role, row.imap_name, row.own_name),
        missing=row.deleted_at is not None, account_id=row.account_id,
    )


async def account_chip(
    session: AsyncSession, scope: Scope, account_id: uuid.UUID,
) -> Chip | None:
    """A mail account, if the scope covers it. Its label is the account's
    name as the person sees it."""

    if not scope.owns_account(account_id):
        return None
    row = (await session.execute(
        select(Account).where(Account.id == account_id)
    )).scalar_one_or_none()
    if row is None:
        return None
    return Chip(
        kind="account", id=str(row.id), label=row.name,
        account_id=row.id, address=row.imap_user,
    )


async def resolve(session: AsyncSession, scope: Scope, kind: str, ident: str) -> Chip | None:
    """The chip a marker names, or None where the scope covers nothing by
    that id."""
    target = _parse(ident)
    if target is None:
        return None
    if kind in ("mail", "thread"):
        return await mail_chip(session, scope, target, as_thread=kind == "thread")
    if kind in ("event", "contact"):
        chip = await dav_chip(session, scope, target)
        return chip if chip is not None and chip.kind == kind else None
    if kind == "order":
        return await order_chip(session, scope, target)
    if kind == "folder":
        return await folder_chip(session, scope, target)
    if kind == "account":
        return await account_chip(session, scope, target)
    return None


async def rewrite_markers(
    db: DatabaseConnection, scope: Scope, text: str,
) -> tuple[str, list[Chip]]:
    """
    The model's text with its markers turned into chips.

    Returns:
        The text with each resolvable marker replaced by `[[chip:N]]` and
        every other marker removed, and the chips in order of N
    """
    text = _OWN_CHIP_MARKER.sub("", text)
    chips: list[Chip] = []
    index_of: dict[tuple[str, str], int] = {}
    replacements: dict[tuple[str, str], str] = {}
    async with db.session() as session:
        for match in MARKER.finditer(text):
            key = (match.group(1), match.group(2).lower())
            if key in replacements:
                continue
            chip = await resolve(session, scope, *key)
            if chip is None:
                replacements[key] = ""
                continue
            index_of[key] = len(chips)
            chips.append(chip)
            replacements[key] = f"[[chip:{index_of[key]}]]"
    rewritten = MARKER.sub(lambda m: replacements[(m.group(1), m.group(2).lower())], text)
    return rewritten, chips


def hide_markers(text: str) -> str:
    """A growing text with its markers left out, a half-written one at the
    end included, for showing before the markers are resolved."""
    text = _PARTIAL_TITLE.sub("", TITLE_MARKER.sub("", text))
    return _PARTIAL_MARKER.sub("", _OWN_CHIP_MARKER.sub("", MARKER.sub("", text)))

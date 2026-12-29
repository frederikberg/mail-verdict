"""
Starting over, and coming back.

A person who has no way in left cannot open what is stored for them, and
nobody else can either. Starting over sets that mailbox aside instead of
deleting it: the `users` row keeps every account, row and way in, and is
marked as parked for a new, empty row the person's sign-ins lead to from then
on. Whenever one of the old ways in turns up, `open_parked` swaps the two.

A parked row is nobody's sign-in. Its accounts stay locked, so nothing is
fetched or filed for it, and nothing at the mail provider is touched.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import delete, func, select, update

from mail_verdict.auth.principal import OWNER_USER_ID, get_principal_resolver
from mail_verdict.auth.sign_ins import get_sign_in_registry
from mail_verdict.content import CURRENT_VERSION
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import (
    AccountOwner,
    AssistantChat,
    GlacierMessage,
    KeyHolder,
    Message,
    Order,
    PipelineRevision,
    User,
    UserIdentity,
)


class NotParked(Exception):
    """No such mailbox set aside by this person."""


async def what_is_lost(db: DatabaseConnection, user_id: uuid.UUID) -> dict[str, Any]:
    """What starting over means, in numbers: what the mail provider still
    has, and what exists only here. Counts need no keys."""
    accounts = select(AccountOwner.account_id).where(AccountOwner.user_id == user_id)
    async with db.session() as session:
        async def count(model: Any, *where: Any) -> int:
            return int(await session.scalar(
                select(func.count()).select_from(model).where(*where)
            ) or 0)

        return {
            "accounts": await count(AccountOwner, AccountOwner.user_id == user_id),
            "at_provider": {"messages": await count(Message, Message.account_id.in_(accounts))},
            "only_here": {
                "archived_messages": await count(
                    GlacierMessage, GlacierMessage.account_id.in_(accounts),
                ),
                "orders": await count(Order, Order.user_id == user_id),
                "rules": await count(PipelineRevision, PipelineRevision.user_id == user_id),
                "chats": await count(AssistantChat, AssistantChat.user_id == user_id),
            },
        }


async def parked_of(db: DatabaseConnection, user_id: uuid.UUID) -> list[tuple[uuid.UUID, datetime]]:
    """The mailboxes a person set aside, newest first."""
    async with db.session() as session:
        rows = await session.execute(
            select(User.id, User.parked_at).where(User.parked_for == user_id)
            .order_by(User.parked_at.desc())
        )
        return [(row.id, row.parked_at) for row in rows]


async def start_over(db: DatabaseConnection, user_id: uuid.UUID) -> uuid.UUID:
    """
    Set a person's mailbox aside and give them a new, empty one.

    Returns:
        The id the person's sign-ins lead to from now on
    """
    new_id = uuid.uuid4()
    async with db.session() as session:
        old = await session.get_one(User, user_id, with_for_update=True)
        session.add(User(
            id=new_id, email=old.email, display_name=old.display_name,
            role="admin" if old.role == "admin" or old.id == OWNER_USER_ID else "user",
            content_version=CURRENT_VERSION, assistant_enabled=old.assistant_enabled,
            assistant_monthly_allowance_tokens=old.assistant_monthly_allowance_tokens,
        ))
        await session.flush()
        await _hand_over(session, user_id, new_id)
        await session.execute(
            update(User).where(User.id == user_id)
            .values(parked_for=new_id, parked_at=datetime.now(timezone.utc))
        )
    _forget()
    return new_id


async def open_parked(db: DatabaseConnection, user_id: uuid.UUID, parked_id: uuid.UUID) -> None:
    """
    Bring a parked mailbox back for the person it belongs to; the caller has
    seen one of its ways in open. The mailbox in use until now is parked in
    its place, or removed if it never got keys.

    Raises:
        NotParked: `parked_id` is no mailbox this person set aside
    """
    async with db.session() as session:
        parked = await session.get(User, parked_id, with_for_update=True)
        if parked is None or parked.parked_for != user_id:
            raise NotParked
        await _hand_over(session, user_id, parked_id)
        await session.execute(
            update(User).where(User.id == parked_id).values(parked_for=None, parked_at=None)
        )
        if await session.get(KeyHolder, user_id) is None:
            await session.execute(delete(User).where(User.id == user_id))
        else:
            await session.execute(
                update(User).where(User.id == user_id)
                .values(parked_for=parked_id, parked_at=datetime.now(timezone.utc))
            )
    _forget()


async def _hand_over(session: Any, from_id: uuid.UUID, to_id: uuid.UUID) -> None:
    """Lead a person's sign-ins, and the mailboxes they set aside earlier, to
    another row. A subject's label is sealed with the keys left behind and
    does not come along."""
    await session.execute(
        update(UserIdentity).where(UserIdentity.user_id == from_id)
        .values(user_id=to_id, label=None).execution_options(synchronize_session=False)
    )
    await session.execute(
        update(User).where(User.parked_for == from_id, User.id != to_id)
        .values(parked_for=to_id)
    )


def _forget() -> None:
    """Drop what this process remembers about who signs in as whom."""
    resolver, registry = get_principal_resolver(), get_sign_in_registry()
    if resolver is not None:
        resolver.forget()
    if registry is not None:
        registry.forget()

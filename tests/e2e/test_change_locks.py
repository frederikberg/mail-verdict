"""
Changing all locks, the answer to a lost phone, for somebody with a mailbox and
a calendar account: the server and PostIMAP seal everything again, the old keys
are deleted, and the person goes on without noticing.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Account, AccountKey, DavAccount, PersonKey
from tests.e2e.helpers import unique_email, wait_for_async
from tests.setup.mail_delivery import build_eml
from tests.setup.stack import Stack


async def _keys(session: AsyncSession, user_id: uuid.UUID, *, retired: bool) -> int:
    """How many keys of the person and their accounts are current, or retired
    and still there."""
    accounts = select(Account.id).where(Account.key_holder_id == user_id)
    dav_accounts = select(DavAccount.id).where(DavAccount.key_holder_id == user_id)
    count = 0
    for model, theirs in (
        (PersonKey, PersonKey.user_id == user_id),
        (AccountKey, or_(
            AccountKey.account_id.in_(accounts), AccountKey.dav_account_id.in_(dav_accounts),
        )),
    ):
        when = model.retired_at.is_not(None) if retired else model.retired_at.is_(None)
        count += await session.scalar(
            select(func.count()).select_from(model).where(theirs, when)
        ) or 0
    return count


@pytest.mark.timeout(400)
@pytest.mark.asyncio
async def test_after_changing_all_locks_no_old_key_is_left(
    stack: Stack, db: DatabaseConnection,
) -> None:
    person = stack.person("lost-a-phone")
    address = unique_email("locks")
    box = person.add_mailbox(address)
    person.add_calendars(f"locks-{uuid.uuid4().hex[:8]}")
    stack.deliver(build_eml(
        sender="bo@example.com", recipient=address, subject="Before", body="Read me after.",
        message_id=f"<{uuid.uuid4()}@example.com>",
    ), address)
    path = f"/api/accounts/{box['id']}/messages"

    def listed() -> dict[str, Any] | None:
        answer = person.client.get(path)
        assert answer.status_code == 200, answer.text
        return next((m for m in answer.json()["messages"] if m["subject"] == "Before"), None)

    mail = stack.wait_for(listed, description="the mail in the list")
    starred = person.client.post(f"/api/messages/{mail['id']}/action", json={"action": "flag"})
    assert starred.status_code == 200, starred.text

    async def left(retired: bool) -> int:
        async with db.session() as session:
            return await _keys(session, person.user_id, retired=retired)

    current = await left(retired=False)
    changed = await person.phone.call(
        "POST", "/api/unlock/locks/change", {"remove": [], **await person.phone.proof()},
    )
    assert changed.status_code == 204, changed.text
    assert await left(retired=False) == current

    async def gone() -> bool:
        return await left(retired=True) == 0

    try:
        await wait_for_async(gone, timeout_s=120, description="the old keys to be deleted")
    except TimeoutError as error:
        report = await asyncio.to_thread(stack.report)
        raise TimeoutError(f"{error}\n\n{report}") from None
    read = person.client.get(f"/api/messages/{mail['id']}")
    assert read.status_code == 200, read.text
    assert read.json()["body_text"].strip() == "Read me after."

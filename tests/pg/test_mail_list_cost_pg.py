"""
What a page of a mail list opens: one envelope per row and nothing else,
whichever way the page is picked. A body, a header or a Message-ID opened
here is paid for by every row of every list.
"""

from __future__ import annotations

import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta

import pytest

from mail_verdict.api.mails import list_message_page
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Account, AccountPrefs, Folder, GlacierMessage
from mail_verdict.seal.codec import SealKey
from tests.helpers.mail_rows import insert_mails, insert_row

_LIVE, _ARCHIVED = 30, 10


async def _seed(db: DatabaseConnection) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """An account with mail in its inbox and in its archive, bodies included."""
    account_id, inbox, archive = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    now = datetime.now(UTC)
    async with db.session() as session:
        await insert_row(session, Account, id=account_id, name="Cost")
        await insert_row(
            session, Folder, id=inbox, account_id=account_id, imap_name="INBOX",
            special_use="inbox",
        )
        await insert_row(
            session, AccountPrefs, account_id=account_id, glacier_enabled=True,
            glacier_folder_id=archive,
        )
        await insert_mails(session, [
            {
                "account_id": account_id, "folder_id": inbox, "imap_uid": n + 1,
                "thread_id": uuid.uuid4(), "message_id": f"<{uuid.uuid4()}@example.com>",
                "subject": f"Mail {n}", "from_addr": "a@example.com", "body_text": "text " * 40,
                "body_html": "<p>text</p>" * 40, "raw_source": b"source" * 40,
                "keywords": ["tag"], "received_at": now - timedelta(minutes=n),
            }
            for n in range(_LIVE)
        ])
        for n in range(_ARCHIVED):
            await insert_row(
                session, GlacierMessage, account_id=account_id, folder_id=archive,
                thread_id=uuid.uuid4(), message_id=f"<{uuid.uuid4()}@example.com>",
                subject=f"Old {n}", from_addr="a@example.com", body_text="text " * 40,
                raw_source=b"source" * 40, received_at=now - timedelta(days=n + 1),
                state="glaciered", visible_at=now,
            )
    return account_id, inbox, archive


@pytest.mark.asyncio
@pytest.mark.parametrize("threaded", [False, True])
async def test_a_row_costs_one_envelope(
    migrated_db: DatabaseConnection, owner_keys: None, monkeypatch: pytest.MonkeyPatch,
    threaded: bool,
) -> None:
    account_id, inbox, archive = await _seed(migrated_db)
    opened: Counter[str] = Counter()
    real_open = SealKey.open

    def counting(self: SealKey, value: bytes, domain: str) -> bytes:
        opened[domain] += 1
        return real_open(self, value, domain)

    monkeypatch.setattr(SealKey, "open", counting)
    for folder_id, rows in ((inbox, _LIVE), (archive, _ARCHIVED), (None, _LIVE + _ARCHIVED)):
        opened.clear()
        async with migrated_db.session() as session:
            page = await list_message_page(
                session, account_id=account_id, folder_id=folder_id, folder_scope=None,
                threaded=threaded, is_seen=None, since=None, before=None, after=None,
                around=None, limit=50,
            )
        assert len(page.messages) == rows
        assert all(m.subject for m in page.messages)
        assert opened == {"message.envelope": rows}

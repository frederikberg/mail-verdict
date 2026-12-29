"""
outbox/pending.py's staging table against a real database: staging a send,
cancelling it before its window passes, and the periodic worker moving a
due, uncancelled row into a real outbox row with its attachments.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Account, Outbox, OutboxAttachment, PendingSend
from mail_verdict.outbox import pending
from mail_verdict.outbox.pending import (
    _process_due_sends,
    cancel_pending_send,
    list_pending_sends,
    stage_send,
)
from mail_verdict.postimap.actions import release_pending_send
from tests.helpers.mail_rows import insert_row

# Functions of the server are called with no request that would open content.
pytestmark = pytest.mark.usefixtures("owner_keys")


async def _seed_account(session: AsyncSession) -> uuid.UUID:

    account_id = uuid.uuid4()
    await insert_row(
        session, Account, id=account_id, name=f"acct-{account_id}", imap_host="imap.example.com",
        imap_port=993, imap_user="user@example.com", imap_password="pw",
    )
    return account_id


async def _stage(
    migrated_db: DatabaseConnection, account_id: uuid.UUID, undo_seconds: float,
) -> uuid.UUID:
    async with migrated_db.session() as session:
        row = await stage_send(
            session,
            account_id=account_id,
            from_addr="me@example.com",
            to_addrs=["them@example.com"],
            cc_addrs=None,
            bcc_addrs=None,
            subject="hi",
            body_text="hi",
            body_html=None,
            in_reply_to=None,
            references=None,
            replaces_message_id=None,
            attachments=[],
            undo_seconds=undo_seconds,
        )
        await session.commit()
        return row.id


class TestStageSend:
    @pytest.mark.asyncio
    async def test_a_staged_send_is_not_yet_in_outbox(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        async with migrated_db.session() as session:
            account_id = await _seed_account(session)
            await session.commit()

        pending_id = await _stage(migrated_db, account_id, undo_seconds=30)

        async with migrated_db.session() as session:
            outbox_row = await session.scalar(select(Outbox).where(Outbox.id == pending_id))
            pending = await session.scalar(
                select(PendingSend).where(PendingSend.id == pending_id)
            )
        assert outbox_row is None
        assert pending is not None
        assert pending.cancelled_at is None

    @pytest.mark.asyncio
    async def test_list_pending_sends_excludes_a_cancelled_row(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        async with migrated_db.session() as session:
            account_id = await _seed_account(session)
            await session.commit()

        pending_id = await _stage(migrated_db, account_id, undo_seconds=30)

        async with migrated_db.session() as session:
            cancelled = await cancel_pending_send(session, pending_id)
            await session.commit()
        assert cancelled is True

        async with migrated_db.session() as session:
            rows = await list_pending_sends(session, [account_id])
        assert rows == []

    @pytest.mark.asyncio
    async def test_cancelling_twice_the_second_time_reports_it_was_too_late(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        async with migrated_db.session() as session:
            account_id = await _seed_account(session)
            await session.commit()

        pending_id = await _stage(migrated_db, account_id, undo_seconds=30)

        async with migrated_db.session() as session:
            first = await cancel_pending_send(session, pending_id)
            await session.commit()
        async with migrated_db.session() as session:
            second = await cancel_pending_send(session, pending_id)
            await session.commit()

        assert first is True
        assert second is False


class TestProcessDueSends:
    @pytest.mark.asyncio
    async def test_a_due_uncancelled_send_becomes_a_real_outbox_row(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        async with migrated_db.session() as session:
            account_id = await _seed_account(session)
            await session.commit()

        # Already in the past, so the worker's next tick claims it
        # immediately rather than racing real clock time.
        pending_id = await _stage(migrated_db, account_id, undo_seconds=-5)

        await _process_due_sends(migrated_db)

        async with migrated_db.session() as session:
            pending = await session.scalar(
                select(PendingSend).where(PendingSend.id == pending_id)
            )
            outbox_row = await session.scalar(
                select(Outbox).where(Outbox.account_id == account_id)
            )
        assert pending is None
        assert outbox_row is not None
        assert outbox_row.subject == "hi"
        assert outbox_row.status == "pending"
        # The identity a caller was handed at staging time is the same
        # identity the real outbox row carries once the window passes --
        # this is what lets a caller follow a send from acceptance through
        # to delivery under one id (see api/outbox.py's list_outbox()).
        assert outbox_row.id == pending_id

    @pytest.mark.asyncio
    async def test_attachments_move_along_with_the_send_content_id_included(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        async with migrated_db.session() as session:
            account_id = await _seed_account(session)
            await session.commit()

        async with migrated_db.session() as session:
            await stage_send(
                session,
                account_id=account_id,
                from_addr="me@example.com",
                to_addrs=["them@example.com"],
                cc_addrs=None,
                bcc_addrs=None,
                subject="pic",
                body_text="see attached",
                body_html='<img src="cid:img1">',
                in_reply_to=None,
                references=None,
                replaces_message_id=None,
                attachments=[("pic.png", "image/png", b"\x89PNG", "img1")],
                undo_seconds=-5,
            )
            await session.commit()

        await _process_due_sends(migrated_db)

        async with migrated_db.session() as session:
            outbox_row = await session.scalar(
                select(Outbox).where(Outbox.account_id == account_id)
            )
            assert outbox_row is not None
            attachment = await session.scalar(
                select(OutboxAttachment).where(OutboxAttachment.outbox_id == outbox_row.id)
            )

        assert attachment is not None
        assert attachment.content_id == "img1"
        assert attachment.filename == "pic.png"

    @pytest.mark.asyncio
    async def test_a_cancelled_send_is_never_processed(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        async with migrated_db.session() as session:
            account_id = await _seed_account(session)
            await session.commit()

        pending_id = await _stage(migrated_db, account_id, undo_seconds=-5)
        async with migrated_db.session() as session:
            await cancel_pending_send(session, pending_id)
            await session.commit()

        await _process_due_sends(migrated_db)

        async with migrated_db.session() as session:
            outbox_row = await session.scalar(
                select(Outbox).where(Outbox.account_id == account_id)
            )
            pending = await session.scalar(
                select(PendingSend).where(PendingSend.id == pending_id)
            )
        assert outbox_row is None
        assert pending is not None

    @pytest.mark.asyncio
    async def test_a_mail_goes_out_although_its_draft_is_gone_and_another_row_cannot_move(
        self, migrated_db: DatabaseConnection, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A draft deleted on another device during the window is no reason to
        keep the mail, and neither is a row in front of it that fails."""
        async with migrated_db.session() as session:
            account_id = await _seed_account(session)
        stuck = await _stage(migrated_db, account_id, undo_seconds=-10)
        due = await _stage(migrated_db, account_id, undo_seconds=-5)
        async with migrated_db.session() as session:
            (await session.get_one(PendingSend, due)).replaces_message_id = uuid.uuid4()

        async def fails_for_one(session: AsyncSession, pending_send_id: uuid.UUID) -> None:
            if pending_send_id == stuck:
                await session.execute(text("SELECT 1 / 0"))
            await release_pending_send(session, pending_send_id)

        monkeypatch.setattr(pending, "release_pending_send", fails_for_one)
        await _process_due_sends(migrated_db)

        async with migrated_db.session() as session:
            assert await session.get(PendingSend, due) is None
            sent = await session.get_one(Outbox, due)
            assert (sent.subject, sent.to_addrs) == ("hi", ["them@example.com"])
            assert sent.replaces_message_id is None
            assert await session.get(Outbox, stuck) is None
            waiting = await session.get_one(PendingSend, stuck)
            await session.delete(waiting)

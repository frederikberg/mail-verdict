"""
A message that sits on its way out far longer than it should becomes a
user-visible alert -- once per message, however many passes see it --
rather than waiting silently. Covers both places a message can wait: an
outbox row PostIMAP has not finished with, and a send held in the undo
staging table that never moved on.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text

from mail_verdict.api.event_ring import EventRing
from mail_verdict.auth.principal import OWNER_USER_ID
from mail_verdict.auth.scope import Scope
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Account, Alert, Outbox, PendingSend
from mail_verdict.outbox.stalled import _find_stalled, raise_stalled_outbox_alerts_once
from tests.helpers.auth import owner_scope
from tests.helpers.mail_rows import insert_row, set_owner

# Functions of the server are called with no request that would open content.
pytestmark = pytest.mark.usefixtures("owner_keys")

_THRESHOLD = timedelta(minutes=10)


async def _pass(db: DatabaseConnection, event_ring: EventRing | None = None) -> None:
    """One pass over the owner's mail."""
    await raise_stalled_outbox_alerts_once(
        db, await Scope.for_user(db, OWNER_USER_ID), event_ring, None, threshold=_THRESHOLD,
    )



async def _seed_inactive_account(db: DatabaseConnection) -> uuid.UUID:
    """Inactive, so PostIMAP never picks up its outbox and every row seeded
    below keeps exactly the status and age it was given; owned by the
    instance owner, whom its alerts reach."""
    account_id = uuid.uuid4()
    async with db.session() as session:
        await insert_row(
            session, Account, id=account_id, name=f"acct-{account_id}",
            imap_host="imap.example.com", imap_port=993, imap_user="user@example.com",
            imap_password="pw", is_active=False,
        )
        await set_owner(session, account_id, OWNER_USER_ID)
        await session.commit()
    return account_id


async def _seed_outbox_row(
    db: DatabaseConnection, account_id: uuid.UUID, *, kind: str, status: str,
    age: timedelta, subject: str,
) -> uuid.UUID:
    outbox_id = uuid.uuid4()
    async with db.session() as session:
        await insert_row(
            session, Outbox, id=outbox_id, account_id=account_id, kind=kind,
            to_addrs=["them@example.com"], subject=subject, body_text="hi", status=status,
            created_at=datetime.now(timezone.utc) - age,
        )
        await session.commit()
    return outbox_id


async def _seed_pending_send(
    db: DatabaseConnection, account_id: uuid.UUID, *, overdue_by: timedelta, subject: str,
    cancelled: bool = False,
) -> uuid.UUID:
    pending_id = uuid.uuid4()
    async with db.session() as session:
        await insert_row(
            session, PendingSend, id=pending_id, account_id=account_id,
            to_addrs=["them@example.com"], subject=subject, body_text="hi",
            send_after=datetime.now(timezone.utc) - overdue_by,
            cancelled_at=datetime.now(timezone.utc) if cancelled else None,
        )
        await session.commit()
    return pending_id


async def _alerts_for(db: DatabaseConnection, account_id: uuid.UUID) -> list[Alert]:
    async with db.session() as session:
        result = await session.execute(
            select(Alert).where(Alert.account_id == account_id, Alert.kind == "outbox_stalled")
        )
        return list(result.scalars().all())


class TestStalledOutbox:
    @pytest.mark.asyncio
    async def test_an_alert_that_names_no_message_holds_up_no_other(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """What is settled is looked up for all alerts at once: one whose key
        cannot be read must not keep a stuck mail from being announced."""
        account_id = await _seed_inactive_account(migrated_db)
        async with migrated_db.session() as session:
            await insert_row(
                session, Alert, id=uuid.uuid4(), user_id=OWNER_USER_ID, kind="outbox_stalled",
                title="?", dedupe_key=f"outbox-stalled:not-an-id-{account_id}",
                deliver_at=datetime.now(timezone.utc),
            )
        await _seed_outbox_row(
            migrated_db, account_id, kind="send", status="pending",
            age=timedelta(hours=1), subject="Stuck behind it",
        )

        await _pass(migrated_db)

        assert len(await _alerts_for(migrated_db, account_id)) == 1

    @pytest.mark.asyncio
    async def test_a_send_pending_past_the_threshold_raises_one_alert(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        account_id = await _seed_inactive_account(migrated_db)
        await _seed_outbox_row(
            migrated_db, account_id, kind="send", status="pending",
            age=timedelta(hours=1), subject="Stuck send",
        )

        await _pass(migrated_db)

        alerts = await _alerts_for(migrated_db, account_id)
        assert len(alerts) == 1
        assert alerts[0].delivered_at is not None, "an undelivered alert never reaches the bell"
        assert alerts[0].dismissed_at is None
        assert alerts[0].body is not None and "Stuck send" in alerts[0].body

    @pytest.mark.asyncio
    async def test_later_passes_do_not_raise_it_again(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """Once, not once per pass -- including after it was dismissed, since
        a dismissed alert is one the user has already seen."""
        account_id = await _seed_inactive_account(migrated_db)
        await _seed_outbox_row(
            migrated_db, account_id, kind="draft", status="processing",
            age=timedelta(hours=1), subject="Stuck draft",
        )

        await _pass(migrated_db)
        async with migrated_db.session() as session:
            await session.execute(
                text("UPDATE alerts SET dismissed_at = now() WHERE account_id = :a"),
                {"a": account_id},
            )
            await session.commit()
        await _pass(migrated_db)
        await _pass(migrated_db)

        assert len(await _alerts_for(migrated_db, account_id)) == 1

    @pytest.mark.asyncio
    async def test_nothing_is_raised_below_the_threshold_or_once_finished(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """Only a row still waiting counts. A failed row is being retried and
        a dead one already has PostIMAP's own notification."""
        account_id = await _seed_inactive_account(migrated_db)
        await _seed_outbox_row(
            migrated_db, account_id, kind="send", status="pending",
            age=timedelta(minutes=1), subject="Fresh send",
        )
        for status in ("sent", "failed", "dead"):
            await _seed_outbox_row(
                migrated_db, account_id, kind="send", status=status,
                age=timedelta(hours=1), subject=f"Old {status} send",
            )

        await _pass(migrated_db)

        assert await _alerts_for(migrated_db, account_id) == []

    @pytest.mark.asyncio
    async def test_a_staged_send_that_never_moved_on_raises_one_alert(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """A due staged send the worker cannot move into outbox is left in
        place -- without this it would wait there forever with nothing
        said. Measured from when it was due, not when it was staged; a
        cancelled one is not waiting for anything."""
        account_id = await _seed_inactive_account(migrated_db)
        await _seed_pending_send(
            migrated_db, account_id, overdue_by=timedelta(hours=1), subject="Stuck staged",
        )
        await _seed_pending_send(
            migrated_db, account_id, overdue_by=timedelta(minutes=1), subject="Just due",
        )
        await _seed_pending_send(
            migrated_db, account_id, overdue_by=timedelta(hours=1), subject="Undone",
            cancelled=True,
        )

        await _pass(migrated_db)
        await _pass(migrated_db)

        alerts = await _alerts_for(migrated_db, account_id)
        assert len(alerts) == 1
        assert alerts[0].body is not None and "Stuck staged" in alerts[0].body

    @pytest.mark.asyncio
    async def test_the_alert_is_announced_live(self, migrated_db: DatabaseConnection) -> None:
        """alert.new over SSE is what refreshes an open bell -- the same
        event a new-mail alert sends."""
        account_id = await _seed_inactive_account(migrated_db)
        await _seed_outbox_row(
            migrated_db, account_id, kind="send", status="pending",
            age=timedelta(hours=1), subject="Announced",
        )
        event_ring = EventRing()

        await _pass(migrated_db, event_ring)

        # On the owner's stream: an alert is announced to whoever owns it.
        events = [
            e for e in await event_ring.replay_from(0, owner_scope().ring_keys())
            if e["event_type"] == "alert.new" and e["data"]["account_id"] == str(account_id)
        ]
        assert len(events) == 1
        assert events[0]["data"]["kind"] == "outbox_stalled"


async def _seed_inactive_account_in_state(
    db: DatabaseConnection, *, state: str, synced_before: bool,
) -> uuid.UUID:
    """Inactive, so the PostIMAP this layer runs leaves it alone -- an
    active account is picked up and synced, and from then on its state is
    PostIMAP's to change rather than the test's."""
    account_id = await _seed_inactive_account(db)
    async with db.session() as session:
        if synced_before:
            await session.execute(
                text(
                    "INSERT INTO sync_state (account_id, last_full_sync, folders_synced, "
                    "folders_total, messages_synced, error_count, updated_at) "
                    "VALUES (:id, now() - interval '1 day', 0, 0, 0, 3, now())"
                ),
                {"id": account_id},
            )
        await session.execute(
            text("UPDATE accounts SET state = :state WHERE id = :id"),
            {"id": account_id, "state": state},
        )
        await session.commit()
    return account_id


async def _alert_body_for_a_stuck_send(
    db: DatabaseConnection, account_id: uuid.UUID,
) -> str:
    await _seed_outbox_row(
        db, account_id, kind="send", status="pending", age=timedelta(hours=1),
        subject="Held send",
    )
    await _pass(db, None)
    alerts = await _alerts_for(db, account_id)
    assert len(alerts) == 1
    assert alerts[0].body is not None and "Held send" in alerts[0].body
    return alerts[0].body


class TestStalledAlertNamesTheAccountState:
    """PostIMAP holds an outbox row pending while its account has no
    connection, so "still waiting" alone hides the usual reason. The alert
    says which of the account-health cases applies, using the contract's
    own reading: `error` is retried, and last_full_sync tells an account
    that worked before from one that never connected."""

    @pytest.mark.asyncio
    async def test_the_pass_reads_each_stuck_rows_account_health(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """Both places a message waits carry the account's health into the
        wording (tests/unit/test_outbox_stalled_describe.py covers that)."""
        account_id = await _seed_inactive_account_in_state(
            migrated_db, state="error", synced_before=True,
        )
        await _seed_outbox_row(
            migrated_db, account_id, kind="send", status="pending",
            age=timedelta(hours=1), subject="Queued while disconnected",
        )
        await _seed_pending_send(
            migrated_db, account_id, overdue_by=timedelta(hours=1),
            subject="Staged while disconnected",
        )

        rows = [
            r for r in await _find_stalled(
            migrated_db, await Scope.for_user(migrated_db, OWNER_USER_ID), _THRESHOLD)
            if r.account_id == account_id
        ]

        assert len(rows) == 2, rows
        for row in rows:
            assert (row.is_active, row.state) == (False, "error"), row
            assert row.last_full_sync is not None, row

    @pytest.mark.asyncio
    async def test_a_paused_account_says_it_is_paused(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        account_id = await _seed_inactive_account(migrated_db)
        body = await _alert_body_for_a_stuck_send(migrated_db, account_id)
        assert "paused" in body, body

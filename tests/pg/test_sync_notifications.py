"""
The notification centre: SyncNotificationRepository, the acknowledge
actions, and the API endpoints, against a real Postgres schema carrying
PostIMAP's own sync_notifications table and grants.
"""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.api.event_ring import EventRing
from mail_verdict.api.folder_management import _require_no_writes_in_flight
from mail_verdict.api.notifications import (
    acknowledge,
    acknowledge_all,
    get_unacknowledged_count,
    list_notifications,
)
from mail_verdict.auth.principal import OWNER_USER_ID
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Account, GlacierMessage, Outbox, SyncNotification
from mail_verdict.database.repository import SyncNotificationRepository
from mail_verdict.postimap.actions import acknowledge_all_notifications, acknowledge_notification
from tests.helpers.mail_rows import insert_row
from tests.helpers.pipeline_pg import insert_user, own_account


async def _seed_account(session: AsyncSession) -> uuid.UUID:
    account_id = uuid.uuid4()
    await insert_row(
        session, Account, id=account_id, name=f"acct-{account_id}", imap_host="imap.example.com",
        imap_port=993, imap_user="user@example.com", imap_password="pw",
    )
    return account_id


async def _seed_notification(
    session: AsyncSession, *, account_id: uuid.UUID, action: str = "flag_add",
    error: str = "NO [CANNOT] Invalid flag", error_class: str = "server_refused",
) -> int:
    """A refused change, sealed as PostIMAP would store it: the error text
    and its readable class are set or unset together (the table's check)."""
    return await insert_row(
        session, SyncNotification, account_id=account_id, action=action, error=error,
        error_class=error_class, detail={},
    )


@pytest.mark.asyncio
async def test_repository_lists_newest_first(
    migrated_db: DatabaseConnection, owner_keys: None,
) -> None:
    async with migrated_db.session() as session:
        account_id = await _seed_account(session)
        first_id = await _seed_notification(session, account_id=account_id, action="flag_add")
        second_id = await _seed_notification(session, account_id=account_id, action="move")

    repo = SyncNotificationRepository(migrated_db)
    rows = await repo.list_for_account(account_id)

    assert [r.id for r in rows] == [second_id, first_id]


@pytest.mark.asyncio
async def test_repository_unacknowledged_only_filter(
    migrated_db: DatabaseConnection, owner_keys: None,
) -> None:
    async with migrated_db.session() as session:
        account_id = await _seed_account(session)
        acked_id = await _seed_notification(session, account_id=account_id)
        unacked_id = await _seed_notification(session, account_id=account_id)
        await acknowledge_notification(session, account_id, acked_id)

    repo = SyncNotificationRepository(migrated_db)
    unacked = await repo.list_for_account(account_id, unacknowledged_only=True)

    assert [r.id for r in unacked] == [unacked_id]
    assert await repo.unacknowledged_count(account_id) == 1


@pytest.mark.asyncio
async def test_acknowledge_all_clears_every_unacknowledged_row(
    migrated_db: DatabaseConnection,
) -> None:
    async with migrated_db.session() as session:
        account_id = await _seed_account(session)
        await _seed_notification(session, account_id=account_id)
        await _seed_notification(session, account_id=account_id)

    async with migrated_db.session() as session:
        await acknowledge_all_notifications(session, account_id)

    repo = SyncNotificationRepository(migrated_db)
    assert await repo.unacknowledged_count(account_id) == 0


@pytest.mark.asyncio
async def test_a_mail_that_did_not_come_back_from_the_archive_is_named(
    migrated_db: DatabaseConnection, owner_keys: None,
) -> None:
    outbox_id = uuid.uuid4()
    async with migrated_db.session() as session:
        account_id = await _seed_account(session)
        await insert_row(
            session, Outbox, id=outbox_id, account_id=account_id, kind="append", status="dead",
            raw_source=b"Subject: Lease", error="NO [OVERQUOTA]", error_class="server_refused",
        )
        await insert_row(
            session, GlacierMessage, id=uuid.uuid4(), user_id=OWNER_USER_ID,
            account_id=account_id, folder_id=uuid.uuid4(), thread_id=uuid.uuid4(),
            msg_key="lease", subject="Lease", state="glaciered", restore_outbox_id=outbox_id,
        )
        await insert_row(
            session, SyncNotification, account_id=account_id, action="append",
            outbox_id=outbox_id, error="NO [OVERQUOTA]", error_class="server_refused", detail={},
        )
    with (
        patch("mail_verdict.api.notifications.get_db_connection", return_value=migrated_db),
        patch(
            "mail_verdict.api.notifications.get_sync_notification_repo",
            return_value=SyncNotificationRepository(migrated_db),
        ),
    ):
        [told] = await list_notifications(account_id, unacknowledged_only=True, limit=10)
    assert told.detail is not None and told.detail["subject"] == "Lease"
    assert told.headline is not None and "copy there is safe" in told.headline


@pytest.mark.asyncio
async def test_api_list_and_ack_endpoints(
    migrated_db: DatabaseConnection, owner_keys: None,
) -> None:
    async with migrated_db.session() as session:
        account_id = await _seed_account(session)
        notification_id = await _seed_notification(
            session, account_id=account_id, action="send",
            error="SMTP 550 relay not permitted",
        )

    listed = await list_notifications(account_id, unacknowledged_only=False, limit=100)
    assert len(listed) == 1
    assert listed[0].id == notification_id
    assert listed[0].action == "send"
    assert listed[0].acknowledged_at is None

    count = await get_unacknowledged_count(account_id)
    assert count.unacknowledged == 1

    await acknowledge(account_id, notification_id)

    count_after = await get_unacknowledged_count(account_id)
    assert count_after.unacknowledged == 0


@pytest.mark.asyncio
async def test_api_ack_all_endpoint(migrated_db: DatabaseConnection) -> None:
    async with migrated_db.session() as session:
        account_id = await _seed_account(session)
        await _seed_notification(session, account_id=account_id)
        await _seed_notification(session, account_id=account_id)

    await acknowledge_all(account_id)

    count = await get_unacknowledged_count(account_id)
    assert count.unacknowledged == 0


_NOTIFICATIONS_EVENT_RING_TARGET = "mail_verdict.api.notifications.get_event_ring"


@pytest.mark.asyncio
async def test_acknowledging_one_announces_itself(migrated_db: DatabaseConnection) -> None:
    """acknowledged_at is a consumer's own read state -- PostIMAP's own
    contract fires a notification event only on insert, never on this
    update, so a second device sharing the account's mailbox needs this
    pushed by hand or its bell badge never catches up."""
    async with migrated_db.session() as session:
        account_id = await _seed_account(session)
        notification_id = await _seed_notification(session, account_id=account_id)

    event_ring = EventRing()
    await event_ring.add(account_id, "connected", {})
    seq_before = event_ring.get_latest_seq()

    with patch(_NOTIFICATIONS_EVENT_RING_TARGET, return_value=event_ring):
        await acknowledge(account_id, notification_id)

    new_events = await event_ring.replay_from(seq_before, {str(account_id)})
    matching = [e for e in new_events if e["event_type"] == "notification.new"]
    assert len(matching) == 1, f"expected one notification.new event, got {new_events!r}"


@pytest.mark.asyncio
async def test_acknowledging_all_announces_itself(migrated_db: DatabaseConnection) -> None:
    async with migrated_db.session() as session:
        account_id = await _seed_account(session)
        await _seed_notification(session, account_id=account_id)
        await _seed_notification(session, account_id=account_id)

    event_ring = EventRing()
    await event_ring.add(account_id, "connected", {})
    seq_before = event_ring.get_latest_seq()

    with patch(_NOTIFICATIONS_EVENT_RING_TARGET, return_value=event_ring):
        await acknowledge_all(account_id)

    new_events = await event_ring.replay_from(seq_before, {str(account_id)})
    matching = [e for e in new_events if e["event_type"] == "notification.new"]
    assert len(matching) == 1, f"expected one notification.new event, got {new_events!r}"


class _Relay:
    """Records the read-sync pushes it is asked to queue."""

    def __init__(self) -> None:
        self.read_syncs: list[str] = []

    def schedule_read_sync(self, db: DatabaseConnection, audience: str) -> None:
        self.read_syncs.append(audience)


@pytest.mark.asyncio
@pytest.mark.parametrize("all_of_them", [False, True])
async def test_acknowledging_wakes_the_owners_phones_to_lower_their_badge(
    migrated_db: DatabaseConnection, all_of_them: bool,
) -> None:
    """An unacknowledged notification counts in the owner's badge, so a phone
    asleep keeps the old number unless it is sent the silent read-sync."""
    owner = await insert_user(migrated_db)
    async with migrated_db.session() as session:
        account_id = await _seed_account(session)
        notification_id = await _seed_notification(session, account_id=account_id)
    await own_account(migrated_db, account_id, owner)
    relay = _Relay()

    with patch(_NOTIFICATIONS_EVENT_RING_TARGET, return_value=None), \
            patch("mail_verdict.api.notifications.get_relay_client_if_ready", return_value=relay):
        if all_of_them:
            await acknowledge_all(account_id)
        else:
            await acknowledge(account_id, notification_id)

    assert relay.read_syncs == [str(owner)]


@pytest.mark.asyncio
async def test_acknowledging_ignores_a_notification_of_another_account(
    migrated_db: DatabaseConnection,
) -> None:
    async with migrated_db.session() as session:
        mine = await _seed_account(session)
        theirs = await _seed_account(session)
        their_notification = await _seed_notification(session, account_id=theirs)

    async with migrated_db.session() as session:
        await acknowledge_notification(session, mine, their_notification)

    repo = SyncNotificationRepository(migrated_db)
    assert await repo.unacknowledged_count(theirs) == 1


@pytest.mark.asyncio
async def test_listing_several_accounts_names_only_those(
    migrated_db: DatabaseConnection, owner_keys: None,
) -> None:
    async with migrated_db.session() as session:
        mine = await _seed_account(session)
        theirs = await _seed_account(session)
        mine_id = await _seed_notification(session, account_id=mine)
        await _seed_notification(session, account_id=theirs)

    rows = await SyncNotificationRepository(migrated_db).list_all([mine])

    assert [r.id for r in rows] == [mine_id]
    assert await SyncNotificationRepository(migrated_db).list_all([]) == []


@pytest.mark.asyncio
async def test_a_mail_that_went_out_is_never_called_failed_and_holds_up_nothing(
    migrated_db: DatabaseConnection, owner_keys: None,
) -> None:
    """Somebody told that such a mail failed sends it again."""
    async with migrated_db.session() as session:
        account_id = await _seed_account(session)
        for values in (
            {"action": "recipients", "detail": {"to": ["x@example.com", "y@example.com"]}},
            {"action": "send", "error": "connection lost", "error_class": "unconfirmed"},
            {"action": "send", "error": "refused", "error_class": "server_refused"},
        ):
            await insert_row(session, SyncNotification, account_id=account_id, **values)

    listed = await list_notifications(account_id, unacknowledged_only=False, limit=10)
    assert [row.headline for row in reversed(listed)] == [
        "Sent, but not to x@example.com, y@example.com", "May have been sent", None,
    ]

    async with migrated_db.session() as session:
        await session.execute(
            update(SyncNotification)
            .where(SyncNotification.account_id == account_id, SyncNotification.action == "send")
            .values(acknowledged_at=func.now())
        )
        await _require_no_writes_in_flight(session, account_id)

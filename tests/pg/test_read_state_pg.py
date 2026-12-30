"""
Read state that follows the mail wherever it goes: a mail alert resolves
itself once its mail is read by any path, and mail in Archive or Trash is
marked read however it got there -- against a real Postgres schema with
PostIMAP's own triggers, so every event below is the payload PostIMAP
actually sends rather than one built by hand.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock

import asyncpg  # type: ignore[import-untyped]
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.alerts.dispatch import (
    _finalize_pending_mail_alerts_once,
    create_mail_alert_for_arrival,
)
from mail_verdict.alerts.resolve import resolve_for_message_event
from mail_verdict.auth.ownership import set_account_owner
from mail_verdict.auth.principal import OWNER_USER_ID
from mail_verdict.auth.scope import Scope
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Alert, Message
from mail_verdict.database.repository import AlertRepository
from mail_verdict.filing import read_state
from mail_verdict.filing.read_state import Cursors, mark_read_on_landing, reconcile_read_state_once
from mail_verdict.postimap.actions import move_message, set_flags
from mail_verdict.postimap.listener import CHANNEL, PostimapEvent, parse_dsn_from_sqlalchemy_url
from mail_verdict.seal.keys import unsealed
from mail_verdict.settings.service import SettingsService
from tests.helpers.mail_rows import insert_mails, insert_row
from tests.helpers.pipeline_pg import insert_user
from tests.helpers.sealed_pg import TEST_KEYS
from tests.pg.test_alerts_pg import _seed_watermark
from tests.pg.test_mark_read_on_file_pg import _seed_account_with_archive

# Functions of the server are called with no request that would open content.
pytestmark = pytest.mark.usefixtures("owner_keys")

_EVENT_TIMEOUT_S = 10.0


async def _reconcile(
    db: DatabaseConnection, settings: SettingsService, cursors: Cursors | None = None,
) -> None:
    """One pass over the owner's accounts."""
    await reconcile_read_state_once(
        db, await Scope.for_user(db, OWNER_USER_ID), None, settings, cursors,
    )


async def _settings(db: DatabaseConnection, *, archive_marks_read: bool = True) -> SettingsService:
    """Written explicitly every time -- the database is shared across the
    whole pg layer, so a default merge would depend on file order."""
    service = SettingsService(db)
    await service.load()
    with unsealed(TEST_KEYS.seeding_ring(OWNER_USER_ID)):
        await service.update_for_user(
            "mail", OWNER_USER_ID, {"mark_read_on_file_to_archive_or_junk": archive_marks_read},
            is_admin=True,
        )
    return service


@contextlib.asynccontextmanager
async def _events(tables_url: str) -> AsyncIterator[asyncio.Queue[PostimapEvent]]:
    """Every postimap_events payload sent while open, parsed the way the
    application's own listener parses it."""
    conn = await asyncpg.connect(parse_dsn_from_sqlalchemy_url(tables_url))
    queue: asyncio.Queue[PostimapEvent] = asyncio.Queue()

    def _on_notify(_conn: Any, _pid: int, _channel: str, payload: str) -> None:
        queue.put_nowait(PostimapEvent.from_payload(json.loads(payload)))

    await conn.add_listener(CHANNEL, _on_notify)
    try:
        yield queue
    finally:
        await conn.remove_listener(CHANNEL, _on_notify)
        await conn.close()


async def _next_event(
    queue: asyncio.Queue[PostimapEvent], message_id: uuid.UUID,
    predicate: Callable[[PostimapEvent], bool],
) -> PostimapEvent:
    """The first message event for this row matching `predicate`."""
    deadline = time.monotonic() + _EVENT_TIMEOUT_S
    while True:
        remaining = deadline - time.monotonic()
        assert remaining > 0, f"no matching postimap event for message {message_id}"
        event = await asyncio.wait_for(queue.get(), timeout=remaining)
        if event.type == "message" and event.id == str(message_id) and predicate(event):
            return event


async def _as_sync(session: AsyncSession) -> None:
    """Make this transaction's writes PostIMAP's own -- origin "sync", the
    shape a change made in another mail client arrives in."""
    await session.execute(text("SET LOCAL postimap.writer = 'sync'"))


async def _insert_message(
    session: AsyncSession, account_id: uuid.UUID, folder_id: uuid.UUID, *,
    imap_uid: int, header: str | None, is_seen: bool = False,
) -> uuid.UUID:
    message_id = uuid.uuid4()
    await insert_row(
        session, Message,
        id=message_id, account_id=account_id, folder_id=folder_id, imap_uid=imap_uid,
        thread_id=uuid.uuid4(), message_id=header, subject="Read state",
        from_addr="sender@example.com", received_at=datetime.now(timezone.utc),
        is_seen=is_seen,
    )
    return message_id


async def _delivered_alert(
    db: DatabaseConnection, account_id: uuid.UUID, message_id: uuid.UUID,
) -> uuid.UUID:
    with unsealed(TEST_KEYS.ring_of_everything()):
        alert = await AlertRepository(db).create_mail_alert(
            account_id=account_id, message_id=message_id, msg_key=f"test-{uuid.uuid4()}".encode(),
            title="Read state", body="sender@example.com", delivered=True,
        )
    assert alert is not None
    return alert.id


async def _alert(db: DatabaseConnection, alert_id: uuid.UUID) -> Alert:
    async with db.session() as session:
        return (await session.execute(select(Alert).where(Alert.id == alert_id))).scalar_one()


async def _is_seen(db: DatabaseConnection, message_id: uuid.UUID) -> bool:
    async with db.session() as session:
        return bool(
            (await session.execute(select(Message.is_seen).where(Message.id == message_id)))
            .scalar_one()
        )


class TestAlertResolvesWhenItsMailIsRead:
    @pytest.mark.asyncio
    async def test_marking_read_through_the_contract_resolves_it(
        self, migrated_db: DatabaseConnection, tables_url: str,
    ) -> None:
        account_id, inbox_id, *_ = await _seed_account_with_archive(migrated_db)
        async with migrated_db.session() as session:
            message_id = await _insert_message(
                session, account_id, inbox_id, imap_uid=1, header=f"<{uuid.uuid4()}@x>",
            )
        alert_id = await _delivered_alert(migrated_db, account_id, message_id)
        ring = AsyncMock()

        async with _events(tables_url) as queue:
            async with migrated_db.session() as session:
                await set_flags(session, message_id, is_seen=True)
            event = await _next_event(queue, message_id, lambda e: e.op == "update")

        assert "is_seen" in event.changed
        assert event.origin == "app"
        assert await resolve_for_message_event(migrated_db, ring, event.id) == [alert_id]
        assert (await _alert(migrated_db, alert_id)).dismissed_at is not None
        ring.add.assert_any_await(str(OWNER_USER_ID), "alert.dismissed", {})

    @pytest.mark.asyncio
    async def test_a_read_flag_from_another_client_resolves_it(
        self, migrated_db: DatabaseConnection, tables_url: str,
    ) -> None:
        account_id, inbox_id, *_ = await _seed_account_with_archive(migrated_db)
        async with migrated_db.session() as session:
            message_id = await _insert_message(
                session, account_id, inbox_id, imap_uid=1, header=f"<{uuid.uuid4()}@x>",
            )
        alert_id = await _delivered_alert(migrated_db, account_id, message_id)

        async with _events(tables_url) as queue:
            async with migrated_db.session() as session:
                await _as_sync(session)
                await session.execute(
                    text("UPDATE messages SET is_seen = true WHERE id = :id"), {"id": message_id},
                )
            event = await _next_event(queue, message_id, lambda e: e.op == "update")

        assert event.origin == "sync"
        assert "is_seen" in event.changed
        assert await resolve_for_message_event(migrated_db, None, event.id) == [alert_id]

    @pytest.mark.asyncio
    async def test_an_unread_message_leaves_its_alert_alone(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        account_id, inbox_id, *_ = await _seed_account_with_archive(migrated_db)
        async with migrated_db.session() as session:
            message_id = await _insert_message(
                session, account_id, inbox_id, imap_uid=1, header=f"<{uuid.uuid4()}@x>",
            )
        alert_id = await _delivered_alert(migrated_db, account_id, message_id)

        assert await resolve_for_message_event(migrated_db, None, str(message_id)) == []
        assert (await _alert(migrated_db, alert_id)).dismissed_at is None

    @pytest.mark.asyncio
    async def test_a_move_to_archive_in_another_client_resolves_it_through_the_new_row(
        self, migrated_db: DatabaseConnection, tables_url: str,
    ) -> None:
        """The phone case end to end: another client moves an unread
        message to Archive, which PostIMAP mirrors as an expunge plus a
        fresh row. Landing marks the fresh row read; that read resolves an
        alert still naming the expunged original, by header."""
        settings = await _settings(migrated_db)
        account_id, inbox_id, _junk, archive_id, _trash = await _seed_account_with_archive(
            migrated_db,
        )
        header = f"<{uuid.uuid4()}@x>"
        async with migrated_db.session() as session:
            original_id = await _insert_message(
                session, account_id, inbox_id, imap_uid=1, header=header,
            )
        alert_id = await _delivered_alert(migrated_db, account_id, original_id)

        async with _events(tables_url) as queue:
            async with migrated_db.session() as session:
                await _as_sync(session)
                await session.execute(
                    text("UPDATE messages SET expunged_at = now() WHERE id = :id"),
                    {"id": original_id},
                )
                moved_id = await _insert_message(
                    session, account_id, archive_id, imap_uid=1, header=header,
                )
            landed = await _next_event(queue, moved_id, lambda e: e.op == "insert")
            assert landed.origin == "sync"
            assert landed.folder_id == str(archive_id)

            assert await mark_read_on_landing(migrated_db, settings, landed) == 1
            read = await _next_event(queue, moved_id, lambda e: "is_seen" in e.changed)

        assert await resolve_for_message_event(migrated_db, None, read.id) == [alert_id]

    @pytest.mark.asyncio
    async def test_a_row_arriving_already_read_resolves_it_on_insert(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """Read first, moved afterwards: the new row is read from the start,
        so no read-state change ever follows its insert."""
        account_id, inbox_id, _junk, archive_id, _trash = await _seed_account_with_archive(
            migrated_db,
        )
        header = f"<{uuid.uuid4()}@x>"
        async with migrated_db.session() as session:
            original_id = await _insert_message(
                session, account_id, inbox_id, imap_uid=1, header=header,
            )
        alert_id = await _delivered_alert(migrated_db, account_id, original_id)
        async with migrated_db.session() as session:
            await session.execute(
                text("UPDATE messages SET expunged_at = now() WHERE id = :id"),
                {"id": original_id},
            )
            moved_id = await _insert_message(
                session, account_id, archive_id, imap_uid=1, header=header, is_seen=True,
            )

        assert await resolve_for_message_event(migrated_db, None, str(moved_id)) == [alert_id]

    @pytest.mark.asyncio
    async def test_a_staged_alert_whose_mail_was_read_is_never_delivered(
        self, migrated_db: DatabaseConnection, owner_keys: None,
    ) -> None:
        settings = await _settings(migrated_db)
        account_id, inbox_id, *_ = await _seed_account_with_archive(migrated_db)
        async with migrated_db.session() as session:
            await _seed_watermark(session, account_id=account_id, folder_id=inbox_id)
            message_id = await _insert_message(
                session, account_id, inbox_id, imap_uid=1, header=f"<{uuid.uuid4()}@x>",
            )
        ring = AsyncMock()
        await create_mail_alert_for_arrival(
            migrated_db, ring, None, account_id=account_id, message_id=message_id,
            settings_service=settings, folder_id=inbox_id,
        )
        async with migrated_db.session() as session:
            alert = (
                await session.execute(select(Alert).where(Alert.message_id == message_id))
            ).scalar_one()
            assert alert.delivered_at is None
            await set_flags(session, message_id, is_seen=True)

        await _finalize_pending_mail_alerts_once(migrated_db, ring, None, settings)

        resolved = await _alert(migrated_db, alert.id)
        assert resolved.dismissed_at is not None
        announced = [call.args[1] for call in ring.add.await_args_list]
        assert "alert.new" not in announced

    @pytest.mark.asyncio
    async def test_mail_read_before_its_alert_existed_is_not_announced(
        self, migrated_db: DatabaseConnection, owner_keys: None,
    ) -> None:
        settings = await _settings(migrated_db)
        account_id, _inbox, _junk, archive_id, _trash = await _seed_account_with_archive(
            migrated_db,
        )
        async with migrated_db.session() as session:
            message_id = await _insert_message(
                session, account_id, archive_id, imap_uid=1, header=f"<{uuid.uuid4()}@x>",
                is_seen=True,
            )
        ring = AsyncMock()
        await create_mail_alert_for_arrival(
            migrated_db, ring, None, account_id=account_id, message_id=message_id,
            settings_service=settings, folder_id=archive_id,
        )

        async with migrated_db.session() as session:
            alert = (
                await session.execute(select(Alert).where(Alert.message_id == message_id))
            ).scalar_one()
        assert alert.dismissed_at is not None
        ring.add.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_sweep_resolves_what_no_event_reported(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        settings = await _settings(migrated_db)
        account_id, inbox_id, *_ = await _seed_account_with_archive(migrated_db)
        async with migrated_db.session() as session:
            read_id = await _insert_message(
                session, account_id, inbox_id, imap_uid=1, header=f"<{uuid.uuid4()}@x>",
                is_seen=True,
            )
            unread_id = await _insert_message(
                session, account_id, inbox_id, imap_uid=2, header=f"<{uuid.uuid4()}@x>",
            )
        read_alert = await _delivered_alert(migrated_db, account_id, read_id)
        unread_alert = await _delivered_alert(migrated_db, account_id, unread_id)

        await _reconcile(migrated_db, settings)

        assert (await _alert(migrated_db, read_alert)).dismissed_at is not None
        assert (await _alert(migrated_db, unread_alert)).dismissed_at is None

    @pytest.mark.asyncio
    async def test_the_sweep_looks_at_one_persons_alerts(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """Every person's pass goes over their own, or each costs what all
        of them have."""
        settings = await _settings(migrated_db)
        theirs = await insert_user(migrated_db)
        TEST_KEYS.vault_of(theirs)
        alerts = {}
        for person in (OWNER_USER_ID, theirs):
            account_id, inbox_id, *_ = await _seed_account_with_archive(migrated_db)
            async with migrated_db.session() as session:
                await set_account_owner(session, account_id, person)
                message_id = await _insert_message(
                    session, account_id, inbox_id, imap_uid=1, header=f"<{uuid.uuid4()}@x>",
                    is_seen=True,
                )
                alerts[person] = []
                for kind in ("mail", "mail_summary"):
                    alert_id = uuid.uuid4()
                    await session.execute(
                        text(
                            "INSERT INTO alerts (id, kind, user_id, account_id, message_id, "
                            "dedupe_key, deliver_at, delivered_at) VALUES (:id, :kind, :user, "
                            ":account, :message, :key, now(), now())"
                        ),
                        {
                            "id": alert_id, "kind": kind, "user": person, "account": account_id,
                            "message": message_id if kind == "mail" else None,
                            "key": f"one-person:{alert_id}",
                        },
                    )
                    alerts[person].append(alert_id)

        await _reconcile(migrated_db, settings)

        async with migrated_db.session() as session:
            dismissed = set(await session.scalars(
                select(Alert.id).where(Alert.dismissed_at.is_not(None))
            ))
        assert set(alerts[OWNER_USER_ID]) <= dismissed
        assert not dismissed & set(alerts[theirs])

    @pytest.mark.asyncio
    async def test_the_sweep_resolves_the_alert_of_mail_deleted_unread_elsewhere(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        settings = await _settings(migrated_db)
        account_id, inbox_id, *_ = await _seed_account_with_archive(migrated_db)
        async with migrated_db.session() as session:
            gone_id = await _insert_message(
                session, account_id, inbox_id, imap_uid=1, header=f"<{uuid.uuid4()}@x>",
            )
            moved_header = f"<{uuid.uuid4()}@x>"
            moved_id = await _insert_message(
                session, account_id, inbox_id, imap_uid=2, header=moved_header,
            )
            await _insert_message(
                session, account_id, inbox_id, imap_uid=3, header=moved_header,
            )
            await session.execute(
                text(
                    "UPDATE messages SET expunged_at = now() - interval '1 hour' "
                    "WHERE id = ANY(:ids)"
                ),
                {"ids": [gone_id, moved_id]},
            )
        gone_alert = await _delivered_alert(migrated_db, account_id, gone_id)
        moved_alert = await _delivered_alert(migrated_db, account_id, moved_id)

        await _reconcile(migrated_db, settings)

        assert (await _alert(migrated_db, gone_alert)).dismissed_at is not None
        # Another live, unread copy of the same mail still counts.
        assert (await _alert(migrated_db, moved_alert)).dismissed_at is None

    @pytest.mark.asyncio
    async def test_the_sweep_waits_out_the_gap_between_the_two_halves_of_a_move(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """Another client's move arrives as an expunge in the source folder
        and, on that folder's own sync, a row in the destination. A sweep
        between the two finds no live copy of mail that is still unread."""
        settings = await _settings(migrated_db)
        account_id, inbox_id, *_ = await _seed_account_with_archive(migrated_db)
        header = f"<{uuid.uuid4()}@x>"
        async with migrated_db.session() as session:
            original_id = await _insert_message(
                session, account_id, inbox_id, imap_uid=1, header=header,
            )
        alert_id = await _delivered_alert(migrated_db, account_id, original_id)
        async with migrated_db.session() as session:
            await session.execute(
                text("UPDATE messages SET expunged_at = now() WHERE id = :id"),
                {"id": original_id},
            )

        await _reconcile(migrated_db, settings)
        assert (await _alert(migrated_db, alert_id)).dismissed_at is None

        async with migrated_db.session() as session:
            await _insert_message(session, account_id, inbox_id, imap_uid=2, header=header)
        await _reconcile(migrated_db, settings)
        assert (await _alert(migrated_db, alert_id)).dismissed_at is None

    @pytest.mark.asyncio
    async def test_the_sweep_resolves_an_alert_whose_mail_row_is_gone(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """Rows PostIMAP purged long after they were expunged leave an alert
        naming nothing; it counts in the badge until something resolves it."""
        settings = await _settings(migrated_db)
        account_id, inbox_id, *_ = await _seed_account_with_archive(migrated_db)
        async with migrated_db.session() as session:
            purged_id = await _insert_message(
                session, account_id, inbox_id, imap_uid=1, header=f"<{uuid.uuid4()}@x>",
            )
        alert_id = await _delivered_alert(migrated_db, account_id, purged_id)
        async with migrated_db.session() as session:
            await session.execute(text("DELETE FROM messages WHERE id = :id"), {"id": purged_id})

        await _reconcile(migrated_db, settings)

        assert (await _alert(migrated_db, alert_id)).dismissed_at is not None


class TestEachOwnersSettingDecides:
    @pytest.mark.asyncio
    async def test_the_reconcile_follows_the_setting_of_the_accounts_owner(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """Two accounts with mail in Archive: the owner who keeps archiving
        unread has it left alone, the other's is marked read."""
        keeps_unread, marks_read = uuid.uuid4(), uuid.uuid4()
        async with migrated_db.session() as session:
            for user in (keeps_unread, marks_read):
                await session.execute(
                    text(
                        "INSERT INTO users (id, display_name, content_version) "
                        "VALUES (:id, :name, 1)"
                    ),
                    {"id": user, "name": f"user-{user}"},
                )
        settings = await _settings(migrated_db)
        for user, archive_marks_read in ((keeps_unread, False), (marks_read, True)):
            with unsealed(TEST_KEYS.ring_of_everything(user)):
                await settings.update_for_user(
                    "mail", user, {"mark_read_on_file_to_archive_or_junk": archive_marks_read},
                    is_admin=False,
                )
        archived: dict[uuid.UUID, uuid.UUID] = {}
        for user in (keeps_unread, marks_read):
            account_id, _inbox, _junk, archive_id, _trash = await _seed_account_with_archive(
                migrated_db,
            )
            async with migrated_db.session() as session:
                await set_account_owner(session, account_id, user)
                archived[user] = await _insert_message(
                    session, account_id, archive_id, imap_uid=1, header=f"<{uuid.uuid4()}@x>",
                )

        for user in (keeps_unread, marks_read):
            with unsealed(TEST_KEYS.ring_of_everything(user)):
                await reconcile_read_state_once(
                    migrated_db, await Scope.for_user(migrated_db, user), None, settings,
                )

        assert not await _is_seen(migrated_db, archived[keeps_unread])
        assert await _is_seen(migrated_db, archived[marks_read])


class TestArchiveAndTrashAreRead:
    @pytest.mark.asyncio
    async def test_landing_in_archive_or_trash_marks_read_and_the_inbox_does_not(
        self, migrated_db: DatabaseConnection, tables_url: str,
    ) -> None:
        settings = await _settings(migrated_db)
        account_id, inbox_id, _junk, archive_id, trash_id = await _seed_account_with_archive(
            migrated_db,
        )
        async with _events(tables_url) as queue:
            async with migrated_db.session() as session:
                await _as_sync(session)
                ids = {
                    folder_id: await _insert_message(
                        session, account_id, folder_id, imap_uid=1, header=f"<{uuid.uuid4()}@x>",
                    )
                    for folder_id in (inbox_id, archive_id, trash_id)
                }
            for message_id in ids.values():
                event = await _next_event(queue, message_id, lambda e: e.op == "insert")
                await mark_read_on_landing(migrated_db, settings, event)

        assert not await _is_seen(migrated_db, ids[inbox_id])
        assert await _is_seen(migrated_db, ids[archive_id])
        assert await _is_seen(migrated_db, ids[trash_id])

    @pytest.mark.asyncio
    async def test_a_move_made_through_the_contract_into_trash_marks_read(
        self, migrated_db: DatabaseConnection, tables_url: str,
    ) -> None:
        settings = await _settings(migrated_db)
        account_id, inbox_id, _junk, _archive, trash_id = await _seed_account_with_archive(
            migrated_db,
        )
        async with migrated_db.session() as session:
            message_id = await _insert_message(
                session, account_id, inbox_id, imap_uid=1, header=f"<{uuid.uuid4()}@x>",
            )
        async with _events(tables_url) as queue:
            async with migrated_db.session() as session:
                await move_message(session, message_id, trash_id)
            event = await _next_event(queue, message_id, lambda e: "folder_id" in e.changed)

        assert await mark_read_on_landing(migrated_db, settings, event) == 1
        assert await _is_seen(migrated_db, message_id)

    @pytest.mark.asyncio
    async def test_with_archiving_left_unread_only_trash_is_marked(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        settings = await _settings(migrated_db, archive_marks_read=False)
        account_id, _inbox, _junk, archive_id, trash_id = await _seed_account_with_archive(
            migrated_db,
        )
        async with migrated_db.session() as session:
            archived = await _insert_message(
                session, account_id, archive_id, imap_uid=1, header=f"<{uuid.uuid4()}@x>",
            )
            trashed = await _insert_message(
                session, account_id, trash_id, imap_uid=1, header=f"<{uuid.uuid4()}@x>",
            )

        await _reconcile(migrated_db, settings)

        assert not await _is_seen(migrated_db, archived)
        assert await _is_seen(migrated_db, trashed)

    @pytest.mark.asyncio
    async def test_the_reconcile_marks_stragglers_and_leaves_the_inbox(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        settings = await _settings(migrated_db)
        account_id, inbox_id, _junk, archive_id, trash_id = await _seed_account_with_archive(
            migrated_db,
        )
        async with migrated_db.session() as session:
            inbox_unread = await _insert_message(
                session, account_id, inbox_id, imap_uid=1, header=f"<{uuid.uuid4()}@x>",
            )
            stragglers = [
                await _insert_message(
                    session, account_id, folder_id, imap_uid=uid, header=f"<{uuid.uuid4()}@x>",
                )
                for folder_id in (archive_id, trash_id)
                for uid in (1, 2)
            ]
            # A move made here and not yet landed: no UID yet.
            pending = await _insert_message(
                session, account_id, inbox_id, imap_uid=3, header=f"<{uuid.uuid4()}@x>",
            )
            await move_message(session, pending, archive_id)
            expunged = await _insert_message(
                session, account_id, archive_id, imap_uid=9, header=f"<{uuid.uuid4()}@x>",
            )
            await session.execute(
                text("UPDATE messages SET expunged_at = now() WHERE id = :id"), {"id": expunged},
            )

        await _reconcile(migrated_db, settings)

        for message_id in [*stragglers, pending]:
            assert await _is_seen(migrated_db, message_id)
        assert not await _is_seen(migrated_db, inbox_unread)
        assert not await _is_seen(migrated_db, expunged)

    @pytest.mark.asyncio
    async def test_an_unread_message_deep_in_a_large_folder_is_reached_over_ticks(
        self, migrated_db: DatabaseConnection, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Each tick reads at most two windows per folder, so a straggler
        below them is reached by the cursor over later ticks rather than by
        a tick reading the whole folder."""
        monkeypatch.setattr(read_state, "_WINDOW", 10)
        settings = await _settings(migrated_db)
        account_id, _inbox, _junk, archive_id, _trash = await _seed_account_with_archive(
            migrated_db,
        )
        async with migrated_db.session() as session:
            await insert_mails(session, [
                {
                    "account_id": account_id, "folder_id": archive_id, "imap_uid": uid,
                    "thread_id": uuid.uuid4(), "message_id": f"<deep-{uid}@x>",
                    "received_at": datetime.now(timezone.utc), "is_seen": uid != 1,
                }
                for uid in range(1, 56)
            ])
            deep_id = (
                await session.execute(
                    text("SELECT id FROM messages WHERE folder_id = :f AND imap_uid = 1"),
                    {"f": archive_id},
                )
            ).scalar_one()

        cursors: read_state.Cursors = {}
        ticks = 0
        while not await _is_seen(migrated_db, deep_id):
            ticks += 1
            assert ticks <= 5, "the cursor never reached the bottom of the folder"
            await _reconcile(migrated_db, settings, cursors)

        # 55 rows, 10 per window: the top window plus one deeper window per
        # tick reaches uid 1 on the fifth tick, not the first.
        assert ticks == 5


# Larger than any real archive this runs against, and large enough that a
# plan reading the whole folder (hundreds of pages) would exceed the
# buffer bound below several times over. Seeding goes through PostIMAP's
# per-row triggers, which is what keeps it from being larger here.
_LARGE_ARCHIVE_ROWS = 20_000


def _plan_nodes(plan: dict[str, Any]) -> list[dict[str, Any]]:
    nodes = [plan]
    for child in plan.get("Plans", []):
        nodes.extend(_plan_nodes(child))
    return nodes


async def _explain(session: AsyncSession, sql: str, params: dict[str, Any]) -> dict[str, Any]:
    result = await session.execute(text(f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {sql}"), params)
    raw = result.scalar_one()
    return (json.loads(raw) if isinstance(raw, str) else raw)[0]["Plan"]


# A block near the top expunged in place, the way PostIMAP mirrors mail
# another client moved out of the folder. PostIMAP's unique (folder_id,
# imap_uid) index still carries these rows; idx_msg_folder_uid_live does not.
_EXPUNGED_UIDS = (15_001, 19_900)


async def _leading_columns(session: AsyncSession, index_name: str) -> list[str]:
    """An index's key columns, in order, from the catalog."""
    result = await session.execute(
        text(
            "SELECT a.attname FROM pg_class c JOIN pg_index x ON x.indexrelid = c.oid "
            "CROSS JOIN LATERAL unnest(x.indkey) WITH ORDINALITY AS k(attnum, position) "
            "JOIN pg_attribute a ON a.attrelid = x.indrelid AND a.attnum = k.attnum "
            "WHERE c.relname = :name ORDER BY k.position"
        ),
        {"name": index_name},
    )
    return list(result.scalars().all())


async def _assert_bounded(
    session: AsyncSession, sql: str, params: dict[str, Any], label: str,
) -> list[str]:
    """No sequential scan, every index read led by (folder_id, imap_uid),
    no node reading more than one window of rows -- counting the ones a
    filter threw away -- and the whole statement a handful of pages.

    Returns:
        The names of the indexes the plan used
    """
    plan = await _explain(session, sql, params)
    nodes = _plan_nodes(plan)
    assert "Seq Scan" not in {n["Node Type"] for n in nodes}, (label, nodes)
    indexes = [n["Index Name"] for n in nodes if "Index Name" in n]
    assert indexes, (label, nodes)
    for name in indexes:
        assert (await _leading_columns(session, name))[:2] == ["folder_id", "imap_uid"], (
            label, name,
        )
    for node in nodes:
        read = (
            node["Actual Rows"] + node.get("Rows Removed by Filter", 0)
            + node.get("Rows Removed by Index Recheck", 0)
        )
        assert read <= read_state._WINDOW, (label, node["Node Type"], read)
    blocks = plan["Shared Hit Blocks"] + plan["Shared Read Blocks"]
    # One window's heap pages plus the index path, not the folder's
    # several hundred pages.
    assert blocks < 100, (label, blocks)
    return indexes


class TestReconcileCostOnALargeArchive:
    @pytest.mark.asyncio
    async def test_each_step_reads_a_bounded_slice_through_existing_indexes(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """The reconcile's statements against an archive larger than any
        real one, with a block of expunged rows near the top. The gate is
        a primary-key read, and whichever of PostIMAP's two (folder_id,
        imap_uid) indexes the planner picks, no statement scans the folder
        and none reads more than one window of rows."""
        account_id, _inbox, _junk, archive_id, _trash = await _seed_account_with_archive(
            migrated_db,
        )
        try:
            async with migrated_db.session() as session:
                # Mirrored the way a first sync would be, events suppressed.
                await session.execute(text("SET LOCAL postimap.backfill = 'on'"))
                await session.execute(
                    text(
                        "INSERT INTO messages (account_id, folder_id, imap_uid, thread_id, "
                        "msg_key, envelope, received_at, is_seen) "
                        "SELECT :account_id, :folder_id, g, gen_random_uuid(), "
                        "uuid_send(gen_random_uuid()), :envelope, now(), g % 50000 <> 7 "
                        "FROM generate_series(1, :rows) g"
                    ),
                    {
                        "account_id": account_id, "folder_id": archive_id,
                        "rows": _LARGE_ARCHIVE_ROWS,
                        # Nothing here opens it.
                        "envelope": TEST_KEYS.account_key(account_id).seal(
                            b"{}", "message.envelope",
                        ),
                    },
                )
            async with migrated_db.session() as session:
                # PostIMAP's own write, so nothing is queued for the server.
                await session.execute(text("SET LOCAL postimap.writer = 'sync'"))
                await session.execute(text("SET LOCAL postimap.backfill = 'on'"))
                await session.execute(
                    text(
                        "UPDATE messages SET expunged_at = now() WHERE folder_id = :folder_id "
                        "AND imap_uid BETWEEN :first AND :last"
                    ),
                    {"folder_id": archive_id, "first": _EXPUNGED_UIDS[0],
                     "last": _EXPUNGED_UIDS[1]},
                )
            async with migrated_db.engine.connect() as conn:
                await conn.execution_options(isolation_level="AUTOCOMMIT")
                # VACUUM too: the expunging UPDATE leaves a dead index entry
                # behind every expunged row in every index until vacuum runs,
                # which any query would read -- a question of when vacuum last
                # ran, not of the statement under test.
                await conn.execute(text("VACUUM ANALYZE messages"))
                await conn.execute(text("ANALYZE folders"))

            window = read_state._WINDOW
            middle = _LARGE_ARCHIVE_ROWS // 2
            statements: dict[str, tuple[str, dict[str, Any]]] = {
                # The top window straddles the expunged block.
                "top window": (read_state.WINDOW_SQL, {
                    "folder_id": archive_id, "low_uid": _LARGE_ARCHIVE_ROWS - window + 1,
                    "high_uid": _LARGE_ARCHIVE_ROWS + 1,
                }),
                "deep window": (read_state.WINDOW_SQL, {
                    "folder_id": archive_id, "low_uid": middle - window, "high_uid": middle,
                }),
                "rows with no UID yet": (read_state.PENDING_SQL, {
                    "folder_id": archive_id, "window": window,
                }),
                "top UID": (read_state.TOP_UID_SQL, {"folder_id": archive_id}),
            }

            async with migrated_db.session() as session:
                gate = await _explain(
                    session, "SELECT unread_count FROM folders WHERE id = :id", {"id": archive_id},
                )
                gate_nodes = _plan_nodes(gate)
                assert "Seq Scan" not in {n["Node Type"] for n in gate_nodes}, gate_nodes
                assert "folders_pkey" in {n.get("Index Name") for n in gate_nodes}, gate_nodes

                for label, (sql, params) in statements.items():
                    await _assert_bounded(session, sql, params, f"planner's choice: {label}")

            async with migrated_db.session() as session:
                # The other index the planner may pick, the one still holding
                # expunged rows: made the only choice for this transaction.
                await session.execute(text("DROP INDEX idx_msg_folder_uid_live"))
                try:
                    used: list[str] = []
                    for label, (sql, params) in statements.items():
                        used += await _assert_bounded(
                            session, sql, params, f"unique index only: {label}",
                        )
                    assert "messages_folder_id_imap_uid_unique" in used, used
                finally:
                    await session.rollback()
            async with migrated_db.session() as session:
                assert (
                    await session.execute(text("SELECT to_regclass('idx_msg_folder_uid_live')"))
                ).scalar_one() is not None

            # A whole tick against it walks exactly two windows down from the
            # top and leaves the cursor there, however much folder remains.
            settings = await _settings(migrated_db)
            cursors: read_state.Cursors = {}
            await _reconcile(migrated_db, settings, cursors)
            assert cursors[archive_id] == _LARGE_ARCHIVE_ROWS - 2 * read_state._WINDOW + 1
        finally:
            async with migrated_db.session() as session:
                await session.execute(text("SET LOCAL postimap.backfill = 'on'"))
                await session.execute(
                    text("DELETE FROM accounts WHERE id = :id"), {"id": account_id},
                )

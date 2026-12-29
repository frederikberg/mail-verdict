"""
Mail that a server files under several folders -- Gmail's labels and All
Mail -- is classified and embedded once: a folder can be switched out of
the pipeline and the semantic index (folder_prefs.pipeline_enabled), the
folder holding everything never runs the pipeline and is never the
Archive, and a new Gmail account's label folders start switched off and
Gmail's own copies hidden.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.api.folder_management import update_folder_prefs
from mail_verdict.api.schemas import FolderPrefsUpdate
from mail_verdict.auth.ownership import set_account_owner
from mail_verdict.auth.principal import OWNER_USER_ID
from mail_verdict.auth.scope import Scope
from mail_verdict.core.folder_roles import account_roles, archive_target
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import (
    Account,
    Folder,
    FolderPrefs,
    Message,
    MessageEmbedding,
    PipelineFolderState,
)
from mail_verdict.embeddings.provider import EMBEDDING_DIMENSIONS
from mail_verdict.embeddings.repository import EmbeddingRepository
from mail_verdict.filing.read_state import Cursors, mark_read_on_landing, reconcile_read_state_once
from mail_verdict.glacier.sweep import _claim_archive_candidates
from mail_verdict.pipeline.enqueue import enqueue_live_arrival, note_arrival
from mail_verdict.postimap.listener import PostimapEvent
from mail_verdict.providers import apply_folder_defaults, apply_folder_defaults_for_event
from mail_verdict.queue.work_queue import WorkQueue
from mail_verdict.seal.keys import sealing_for
from mail_verdict.settings.service import SettingsService
from tests.helpers.mail_rows import insert_row
from tests.pg.test_embedding_gate import (
    _delete_pipeline_runs,
    _seed_message,
    _seed_synced_account_and_inbox,
    _settings,
    _unique_model,
)

# Functions of the server are called with no request that would open content.
pytestmark = pytest.mark.usefixtures("owner_keys")


async def _reconcile(
    db: DatabaseConnection, settings: SettingsService, cursors: Cursors | None = None,
) -> None:
    """One pass over the owner's accounts."""
    await reconcile_read_state_once(
        db, await Scope.for_user(db, OWNER_USER_ID), None, settings, cursors,
    )


async def _add_folder(
    session: AsyncSession, account_id: uuid.UUID, name: str, *,
    special_use: str | None = None, watermarked: bool = True,
) -> uuid.UUID:
    folder_id = uuid.uuid4()
    await insert_row(
        session, Folder, id=folder_id, account_id=account_id, imap_name=name,
        special_use=special_use, initial_sync_done=True,
    )
    if watermarked:
        await insert_row(
            session, PipelineFolderState, folder_id=folder_id, account_id=account_id,
            backfill_completed_at=datetime.now(timezone.utc) - timedelta(hours=1),
        )
    return folder_id


async def _copy_of(
    session: AsyncSession, original: uuid.UUID, folder_id: uuid.UUID,
) -> uuid.UUID:
    """The same message (same Message-ID header) filed in another folder."""
    copy_id = uuid.uuid4()
    await session.execute(
        text(
            "INSERT INTO messages "
            "(id, account_id, folder_id, imap_uid, thread_id, msg_key, message_id, "
            "message_id_hash, envelope, body_text, received_at, size_bytes, created_at) "
            "SELECT :copy_id, account_id, :folder_id, imap_uid + 1000, thread_id, msg_key, "
            "message_id, message_id_hash, envelope, body_text, received_at, size_bytes, "
            "created_at "
            "FROM messages WHERE id = :original"
        ),
        {"copy_id": copy_id, "folder_id": folder_id, "original": original},
    )
    return copy_id


async def _set_prefs(
    session: AsyncSession, folder_id: uuid.UUID, *,
    pipeline_enabled: bool | None = None, special_use_override: str | None = None,
) -> None:
    await insert_row(
        session, FolderPrefs, folder_id=folder_id, pipeline_enabled=pipeline_enabled,
        special_use_override=special_use_override,
    )


async def _embedding_message_ids(db: DatabaseConnection, account_id: uuid.UUID) -> set[uuid.UUID]:
    async with db.session() as session:
        rows = await session.execute(
            text("SELECT message_id FROM message_embeddings WHERE account_id = :a"),
            {"a": account_id},
        )
        return {row.message_id for row in rows}


@pytest.mark.asyncio
async def test_a_switched_off_folder_is_never_embedded(migrated_db: DatabaseConnection) -> None:
    settings_service = await _settings(migrated_db)
    model = _unique_model()
    async with migrated_db.session() as session:
        account_id, inbox_id = await _seed_synced_account_and_inbox(session)
        label_id = await _add_folder(session, account_id, "Receipts")
        await _set_prefs(session, label_id, pipeline_enabled=False)
        inbox_mail = await _seed_message(session, account_id=account_id, folder_id=inbox_id)
        label_mail = await _copy_of(session, inbox_mail, label_id)
        await session.commit()

    event = PostimapEvent(
        v=1, type="message", op="insert", id=str(label_mail), account_id=str(account_id),
        origin="sync",
    )
    await enqueue_live_arrival(migrated_db, event, settings_service)
    assert await _embedding_message_ids(migrated_db, account_id) == set()

    candidates, inserted = await EmbeddingRepository(migrated_db).enqueue_missing_batch(
        model=model, batch_size=50, account_ids=[account_id],
    )

    assert (candidates, inserted) == (1, 1)
    assert await _embedding_message_ids(migrated_db, account_id) == {inbox_mail}
    status = await EmbeddingRepository(migrated_db).status(model=model, account_ids=[account_id])
    assert status.in_scope == 1


@pytest.mark.asyncio
async def test_mail_in_the_inbox_is_classified_when_its_embedding_sits_on_the_all_mail_copy(
    migrated_db: DatabaseConnection,
) -> None:
    """The embedding belongs to whichever copy was embedded first. When
    that is the All Mail copy, the run goes to the inbox copy -- All Mail
    itself never runs the pipeline, so nothing else would classify it."""
    settings_service = await _settings(migrated_db)
    embedding_repo = EmbeddingRepository(migrated_db)
    model = _unique_model()
    async with migrated_db.session() as session:
        account_id, inbox_id = await _seed_synced_account_and_inbox(session)
        all_mail_id = await _add_folder(session, account_id, "[Gmail]/All Mail", special_use="all")
        inbox_mail = await _seed_message(session, account_id=account_id, folder_id=inbox_id)
        archive_mail = await _copy_of(session, inbox_mail, all_mail_id)
        await note_arrival(session, account_id=account_id, message_id=archive_mail)
        await session.commit()

    assert await embedding_repo.enqueue_one(
        account_id=account_id, message_id=archive_mail, model=model,
    )
    assert not await embedding_repo.enqueue_one(
        account_id=account_id, message_id=inbox_mail, model=model,
    )
    work_queue = WorkQueue(migrated_db, MessageEmbedding.__table__)
    claimed = await work_queue.claim_batch(worker_id="w1", batch_size=10, lease_seconds=30)
    item = next(row for row in claimed if row["message_id"] == archive_mail)
    assert await embedding_repo.write_result(
        item["id"], worker_id="w1", embedding=[0.1] * EMBEDDING_DIMENSIONS, model=model,
        content_level="full", source_hash="abc", settings_service=settings_service,
    )

    async with migrated_db.session() as session:
        runs = (
            await session.execute(
                text("SELECT message_id FROM pipeline_runs WHERE account_id = :a"),
                {"a": account_id},
            )
        ).all()
    assert [row.message_id for row in runs] == [inbox_mail]

    await _delete_pipeline_runs(migrated_db, account_id)


@pytest.mark.asyncio
async def test_a_switched_off_folder_never_gets_a_pipeline_run(
    migrated_db: DatabaseConnection,
) -> None:
    settings_service = await _settings(migrated_db)
    embedding_repo = EmbeddingRepository(migrated_db)
    model = _unique_model()
    async with migrated_db.session() as session:
        account_id, _inbox_id = await _seed_synced_account_and_inbox(session)
        label_id = await _add_folder(session, account_id, "Receipts")
        await _set_prefs(session, label_id, pipeline_enabled=False)
        label_mail = await _seed_message(session, account_id=account_id, folder_id=label_id)
        await session.commit()

    # An embedding that exists anyway (written before the switch was turned off).
    async with migrated_db.session() as session:
        await session.execute(
            text(
                "INSERT INTO message_embeddings "
                "(id, user_id, account_id, msg_key, message_id, model) "
                "SELECT gen_random_uuid(), :owner, account_id, :key, id, :model "
                "FROM messages WHERE id = :id"
            ),
            {"owner": OWNER_USER_ID, "key": uuid.uuid4().bytes, "model": model, "id": label_mail},
        )
        await session.commit()
    work_queue = WorkQueue(migrated_db, MessageEmbedding.__table__)
    claimed = await work_queue.claim_batch(worker_id="w1", batch_size=50, lease_seconds=30)
    item = next(row for row in claimed if row["message_id"] == label_mail)
    await embedding_repo.write_result(
        item["id"], worker_id="w1", embedding=[0.1] * EMBEDDING_DIMENSIONS, model=model,
        content_level="full", source_hash="abc", settings_service=settings_service,
    )

    async with migrated_db.session() as session:
        count = (
            await session.execute(
                text("SELECT count(*) FROM pipeline_runs WHERE account_id = :a"),
                {"a": account_id},
            )
        ).scalar_one()
    assert count == 0


async def _prefs_of(db: DatabaseConnection, folder_id: uuid.UUID) -> dict[str, Any]:
    async with db.session() as session:
        row = (
            await session.execute(
                select(
                    FolderPrefs.special_use_override, FolderPrefs.pipeline_enabled,
                    FolderPrefs.is_visible, FolderPrefs.display_name,
                ).where(FolderPrefs.folder_id == folder_id)
            )
        ).one_or_none()
    return dict(row._mapping) if row else {}


async def _seed_account(
    session: AsyncSession, host: str, *, is_active: bool = False,
) -> uuid.UUID:
    """An account on `host`; inactive unless asked, so the test PostIMAP
    never tries to reach a real provider."""
    account_id = uuid.uuid4()
    await insert_row(
        session, Account, id=account_id, name=f"acct-{account_id}", imap_host=host, imap_port=993,
        imap_user="user@example.com", imap_password="pw", is_active=is_active,
    )
    await set_account_owner(session, account_id, OWNER_USER_ID)
    return account_id


async def _defaults_applied(
    session: AsyncSession, account_id: uuid.UUID, folders: dict[str, str | None],
) -> dict[str, uuid.UUID]:
    """Folders as PostIMAP lists them, each given the provider defaults the
    folder event applies."""
    ids = {
        name: await _add_folder(session, account_id, name, special_use=role)
        for name, role in folders.items()
    }
    for folder_id in ids.values():
        await apply_folder_defaults(session, account_id=account_id, folder_id=folder_id)
    return ids


@pytest.mark.asyncio
async def test_a_gmail_account_defaults_its_folders(migrated_db: DatabaseConnection) -> None:
    async with migrated_db.session() as session:
        account_id = await _seed_account(session, "imap.gmail.com")
        folders = await _defaults_applied(session, account_id, {
            "INBOX": "inbox", "[Gmail]": None, "[Gmail]/Sent Mail": "sent",
            "[Gmail]/All Mail": "all", "[Gmail]/Starred": "flagged", "[Gmail]/Important": None,
            "Receipts": None,
        })
        await session.commit()

    prefs = {name: await _prefs_of(migrated_db, fid) for name, fid in folders.items()}
    roles = await _roles(migrated_db, account_id)

    assert prefs["INBOX"] == {} and prefs["[Gmail]/Sent Mail"] == {}
    assert roles["all"] == folders["[Gmail]/All Mail"] and roles["archive"] is None
    assert prefs["[Gmail]/All Mail"]["display_name"] == "All Mail"
    assert prefs["[Gmail]/All Mail"]["is_visible"] is True
    assert prefs["[Gmail]"]["is_visible"] is False
    for own_copy, name in (("[Gmail]/Starred", "Starred"), ("[Gmail]/Important", "Important")):
        assert prefs[own_copy]["is_visible"] is False
        assert prefs[own_copy]["display_name"] == name
        assert prefs[own_copy]["pipeline_enabled"] is False
    assert prefs["Receipts"]["is_visible"] is True
    assert prefs["Receipts"]["pipeline_enabled"] is False


@pytest.mark.asyncio
async def test_a_gmail_account_in_another_language_gets_the_same_defaults(
    migrated_db: DatabaseConnection,
) -> None:
    async with migrated_db.session() as session:
        account_id = await _seed_account(session, "imap.gmail.com")
        folders = await _defaults_applied(session, account_id, {
            "[Google Mail]/Alle Nachrichten": "all", "[Google Mail]/Wichtig": None,
        })
        await session.commit()

    everything = await _prefs_of(migrated_db, folders["[Google Mail]/Alle Nachrichten"])
    important = await _prefs_of(migrated_db, folders["[Google Mail]/Wichtig"])
    assert everything["display_name"] == "Alle Nachrichten"
    assert important["is_visible"] is False and important["display_name"] == "Wichtig"


@pytest.mark.asyncio
async def test_another_server_keeps_its_folders_and_names_the_one_holding_everything(
    migrated_db: DatabaseConnection,
) -> None:
    async with migrated_db.session() as session:
        account_id = await _seed_account(session, "imap.example.com")
        folders = await _defaults_applied(
            session, account_id, {"Everything": "all", "Projects": None, "Starred": "flagged"},
        )
        await session.commit()

    assert (await _prefs_of(migrated_db, folders["Everything"]))["display_name"] == "Everything"
    assert await _prefs_of(migrated_db, folders["Projects"]) == {}
    assert await _prefs_of(migrated_db, folders["Starred"]) == {}
    assert (await _roles(migrated_db, account_id))["archive"] is None


@pytest.mark.asyncio
async def test_a_choice_made_since_survives_the_defaults(migrated_db: DatabaseConnection) -> None:
    async with migrated_db.session() as session:
        account_id = await _seed_account(session, "imap.gmail.com")
        label = await _add_folder(session, account_id, "Receipts")
        starred = await _add_folder(session, account_id, "[Gmail]/Starred", special_use="flagged")
        await _set_prefs(session, label, pipeline_enabled=True)
        await insert_row(
            session, FolderPrefs, folder_id=starred, is_visible=True, display_name="Stars",
        )
        for folder_id in (label, starred):
            await apply_folder_defaults(session, account_id=account_id, folder_id=folder_id)
        await session.commit()

    assert (await _prefs_of(migrated_db, label))["pipeline_enabled"] is True
    shown = await _prefs_of(migrated_db, starred)
    assert (shown["is_visible"], shown["display_name"]) == (True, "Stars")


async def _roles(db: DatabaseConnection, account_id: uuid.UUID) -> dict[str, uuid.UUID | None]:
    async with db.session() as session:
        return await account_roles(session, account_id)


async def _unread_in_all_mail(
    db: DatabaseConnection,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """An active account whose folder holding everything got the defaults,
    with a new unread mail there -- the copy of an inbox mail Gmail files in
    All Mail. Returns (account_id, all_mail_id, message_id)."""
    async with db.session() as session:
        account_id = await _seed_account(session, "imap.example.com", is_active=True)
        folders = await _defaults_applied(
            session, account_id, {"INBOX": "inbox", "All Mail": "all"},
        )
        message_id = await _seed_message(
            session, account_id=account_id, folder_id=folders["All Mail"],
        )
        await session.commit()
    return account_id, folders["All Mail"], message_id


async def _is_seen(db: DatabaseConnection, message_id: uuid.UUID) -> bool:
    async with db.session() as session:
        seen = await session.scalar(
            text("SELECT is_seen FROM messages WHERE id = :id"), {"id": message_id},
        )
    return bool(seen)


@pytest.mark.asyncio
async def test_new_mail_in_the_folder_holding_everything_stays_unread(
    migrated_db: DatabaseConnection,
) -> None:
    """Mail kept read in the Archive must never reach the copy of new inbox
    mail in All Mail: on Gmail the read flag is the message's, so the
    inbox copy would read as read too."""
    settings_service = await _settings(migrated_db)
    await settings_service.update_for_user(
        "mail", OWNER_USER_ID, {"mark_read_on_file_to_archive_or_junk": True}, is_admin=True,
    )
    account_id, all_mail_id, message_id = await _unread_in_all_mail(migrated_db)
    landed = PostimapEvent(
        v=1, type="message", op="insert", id=str(message_id), account_id=str(account_id),
        folder_id=str(all_mail_id), origin="sync",
    )

    assert await mark_read_on_landing(migrated_db, settings_service, landed) == 0
    await _reconcile(migrated_db, settings_service)

    assert not await _is_seen(migrated_db, message_id)


@pytest.mark.asyncio
async def test_a_label_named_archive_inside_another_is_never_the_archive(
    migrated_db: DatabaseConnection,
) -> None:
    """With no Archive folder, a nested label called Archive must not be
    found by its name: its unread mail would be marked read, inbox copies
    with it, and the Archive button would file there."""
    settings_service = await _settings(migrated_db)
    await settings_service.update_for_user(
        "mail", OWNER_USER_ID, {"mark_read_on_file_to_archive_or_junk": True}, is_admin=True,
    )
    async with migrated_db.session() as session:
        account_id = await _seed_account(session, "imap.example.com", is_active=True)
        folders = await _defaults_applied(session, account_id, {
            "INBOX": "inbox", "All Mail": "all", "Projekte/Archive": None,
        })
        message_id = await _seed_message(
            session, account_id=account_id, folder_id=folders["Projekte/Archive"],
        )
        await session.commit()
    landed = PostimapEvent(
        v=1, type="message", op="insert", id=str(message_id), account_id=str(account_id),
        folder_id=str(folders["Projekte/Archive"]), origin="sync",
    )

    assert await mark_read_on_landing(migrated_db, settings_service, landed) == 0
    await _reconcile(migrated_db, settings_service)

    assert not await _is_seen(migrated_db, message_id)
    assert (await _roles(migrated_db, account_id))["archive"] is None
    async with migrated_db.session() as session:
        assert await archive_target(session, account_id) == folders["All Mail"]


@pytest.mark.asyncio
async def test_the_glacier_sweep_takes_nothing_from_the_folder_holding_everything(
    migrated_db: DatabaseConnection,
) -> None:
    account_id, _all_mail_id, message_id = await _unread_in_all_mail(migrated_db)
    async with migrated_db.session() as session:
        with sealing_for(account_id):
            await session.execute(
                update(Message).where(Message.id == message_id)
                .values(
                    raw_source=b"x", raw_source_digest=b"x",
                    received_at=func.now() - timedelta(days=400),
                )
                .execution_options(synchronize_session=False)
            )
        await session.commit()

    claimed = await _claim_archive_candidates(
        migrated_db, account_id, auto_days=30, batch_size=10,
    )

    assert claimed == []


@pytest.mark.asyncio
async def test_the_folder_prefs_route_switches_a_folder_and_reports_the_effective_state(
    migrated_db: DatabaseConnection,
) -> None:
    async with migrated_db.session() as session:
        account_id, _inbox = await _seed_synced_account_and_inbox(session)
        label = await _add_folder(session, account_id, "Receipts")
        trash = await _add_folder(session, account_id, "Trash", special_use="trash")
        await session.commit()

    switched_off = await update_folder_prefs(label, FolderPrefsUpdate(pipeline_enabled=False))
    switched_on = await update_folder_prefs(label, FolderPrefsUpdate(pipeline_enabled=True))
    reset = await update_folder_prefs(label, FolderPrefsUpdate(pipeline_enabled=None))
    forced_trash = await update_folder_prefs(trash, FolderPrefsUpdate(pipeline_enabled=True))

    assert switched_off.pipeline_enabled is False
    assert switched_on.pipeline_enabled is True
    assert reset.pipeline_enabled is True
    assert (await _prefs_of(migrated_db, label))["pipeline_enabled"] is None
    assert forced_trash.pipeline_enabled is False


@pytest.mark.asyncio
async def test_a_folder_event_sets_the_defaults_of_the_folder_it_names(
    migrated_db: DatabaseConnection,
) -> None:
    async with migrated_db.session() as session:
        account_id = await _seed_account(session, "imap.googlemail.com")
        label = await _add_folder(session, account_id, "Receipts", watermarked=False)
        await session.commit()

    await apply_folder_defaults_for_event(
        migrated_db,
        PostimapEvent(
            v=1, type="folder", op="insert", id=str(label), account_id=str(account_id),
            folder_id=str(label), origin="sync",
        ),
    )

    assert (await _prefs_of(migrated_db, label))["pipeline_enabled"] is False

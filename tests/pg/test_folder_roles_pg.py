"""
A role belongs to one folder per account (core/folder_roles.py): giving it
to a folder takes it from the folder that had it, an undo puts both back,
INBOX stays the inbox, and the folder every button files into is the same
on every call. The Archive action falls back to the folder holding every
mail only while the account has no archive folder.
"""

from __future__ import annotations

import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.api.folder_management import update_folder_prefs
from mail_verdict.api.mails import _resolve_special_folder
from mail_verdict.api.schemas import FolderPrefsUpdate
from mail_verdict.core.folder_roles import (
    EFFECTIVE_ROLE_SQL,
    NO_ROLE,
    RoleRefused,
    account_roles,
    restore_roles,
    set_folder_role,
)
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Account
from tests.helpers.mail_rows import insert_row


async def _account(session: AsyncSession) -> uuid.UUID:
    account_id = uuid.uuid4()
    await insert_row(
        session, Account, id=account_id, name=f"acct-{account_id}", imap_host="imap.example.com",
        imap_port=993, imap_user="user@example.com", imap_password="pw", is_active=False,
    )
    return account_id


async def _folder(
    session: AsyncSession, account_id: uuid.UUID, name: str, role: str | None = None,
    *, created: str = "now()",
) -> uuid.UUID:
    folder_id = uuid.uuid4()
    await session.execute(
        text(
            "INSERT INTO folders (id, account_id, imap_name, special_use, created_at) "
            f"VALUES (:id, :account_id, :name, :role, {created})"
        ),
        {"id": folder_id, "account_id": account_id, "name": name, "role": role},
    )
    return folder_id


async def _explicit(session: AsyncSession, folder_id: uuid.UUID, role: str | None) -> None:
    await session.execute(
        text(
            "INSERT INTO folder_prefs (user_id, folder_id, special_use_override) "
            "VALUES ('00000000-0000-0000-0000-000000000001', "
            ":id, :role) "
            "ON CONFLICT (folder_id) DO UPDATE SET special_use_override = :role"
        ),
        {"id": folder_id, "role": role},
    )


async def _roles(db: DatabaseConnection, account_id: uuid.UUID) -> dict[str, uuid.UUID | None]:
    async with db.session() as session:
        return await account_roles(session, account_id)


@pytest.mark.asyncio
async def test_giving_a_role_takes_it_from_the_folder_that_had_it_and_undo_restores_both(
    migrated_db: DatabaseConnection,
) -> None:
    async with migrated_db.session() as session:
        account_id = await _account(session)
        await _folder(session, account_id, "INBOX", "inbox")
        flagged = await _folder(session, account_id, "Archive", "archive")
        chosen = await _folder(session, account_id, "Old Mail")
        named = await _folder(session, account_id, "Stuff")
        await _explicit(session, named, "archive")
        await session.commit()
    assert (await _roles(migrated_db, account_id))["archive"] == named

    async with migrated_db.session() as session:
        changes = await set_folder_role(session, chosen, "archive")
    assert (await _roles(migrated_db, account_id))["archive"] == chosen

    async with migrated_db.session() as session:
        await set_folder_role(session, chosen, NO_ROLE)
    assert (await _roles(migrated_db, account_id))["archive"] is None, (
        "the folders that lost the role must not get it back through their server flag"
    )

    async with migrated_db.session() as session:
        await set_folder_role(session, chosen, "archive")
        await restore_roles(session, changes)
    assert (await _roles(migrated_db, account_id))["archive"] == named
    assert await _holders(migrated_db, account_id, "archive") == {named}, (
        "an undo never brings back a second archive"
    )
    async with migrated_db.session() as session:
        await set_folder_role(session, flagged, None)
    assert await _holders(migrated_db, account_id, "archive") == {flagged}


async def _holders(db: DatabaseConnection, account_id: uuid.UUID, role: str) -> set[uuid.UUID]:
    """Every folder the sweeps and the read-state pass treat as `role`."""
    async with db.session() as session:
        rows = await session.execute(
            text(
                "SELECT f.id FROM folders f LEFT JOIN folder_prefs fp ON fp.folder_id = f.id "
                f"WHERE f.account_id = :a AND f.deleted_at IS NULL AND {EFFECTIVE_ROLE_SQL} = :r"
            ),
            {"a": account_id, "r": role},
        )
        return {row.id for row in rows}


@pytest.mark.asyncio
async def test_a_folder_losing_a_role_never_falls_back_onto_a_role_another_folder_holds(
    migrated_db: DatabaseConnection,
) -> None:
    """Retention empties every folder that reads as Trash: a folder whose
    server calls it Trash, made the Junk by hand, must not turn back into a
    second Trash when the Junk role moves on."""
    async with migrated_db.session() as session:
        account_id = await _account(session)
        await _folder(session, account_id, "INBOX", "inbox")
        trash = await _folder(session, account_id, "Trash", "trash")
        old_trash = await _folder(session, account_id, "Deleted Items", "trash")
        spam = await _folder(session, account_id, "Spam")
        await session.commit()
    async with migrated_db.session() as session:
        await set_folder_role(session, trash, "trash")
        await set_folder_role(session, old_trash, "junk")
    assert await _holders(migrated_db, account_id, "trash") == {trash}

    async with migrated_db.session() as session:
        changes = await set_folder_role(session, spam, "junk")
    assert await _holders(migrated_db, account_id, "trash") == {trash}
    assert await _holders(migrated_db, account_id, "junk") == {spam}

    async with migrated_db.session() as session:
        await restore_roles(session, changes)
    assert await _holders(migrated_db, account_id, "trash") == {trash}
    assert await _holders(migrated_db, account_id, "junk") == {old_trash}


@pytest.mark.asyncio
async def test_inbox_never_leaves_inbox(migrated_db: DatabaseConnection) -> None:
    async with migrated_db.session() as session:
        account_id = await _account(session)
        inbox = await _folder(session, account_id, "INBOX", "inbox")
        other = await _folder(session, account_id, "Incoming")
        await session.commit()

    for folder_id, role in ((inbox, NO_ROLE), (inbox, "archive"), (other, "inbox")):
        with pytest.raises(RoleRefused):
            async with migrated_db.session() as session:
                await set_folder_role(session, folder_id, role)
    assert (await _roles(migrated_db, account_id))["inbox"] == inbox


@pytest.mark.asyncio
async def test_the_answer_prefers_explicit_then_server_then_name_and_ignores_deleted(
    migrated_db: DatabaseConnection,
) -> None:
    async with migrated_db.session() as session:
        account_id = await _account(session)
        by_name = await _folder(session, account_id, "INBOX.Junk")
        by_flag_new = await _folder(session, account_id, "Spam2", "junk")
        by_flag_old = await _folder(
            session, account_id, "Spam1", "junk", created="now() - interval '1 day'",
        )
        gone = await _folder(session, account_id, "Gone", "trash")
        await session.execute(
            text("UPDATE folders SET deleted_at = now() WHERE id = :id"), {"id": gone},
        )
        await session.commit()

    roles = await _roles(migrated_db, account_id)
    assert roles["junk"] == by_flag_old
    assert roles["trash"] is None
    async with migrated_db.session() as session:
        await _explicit(session, by_name, "junk")
    assert (await _roles(migrated_db, account_id))["junk"] == by_name
    async with migrated_db.session() as session:
        await _explicit(session, by_name, None)
        await _explicit(session, by_flag_old, NO_ROLE)
        await _explicit(session, by_flag_new, NO_ROLE)
    assert (await _roles(migrated_db, account_id))["junk"] == by_name
    async with migrated_db.session() as session:
        await _explicit(session, by_name, NO_ROLE)
    assert (await _roles(migrated_db, account_id))["junk"] is None, (
        "a folder whose role was taken away is no name-fallback candidate either"
    )


@pytest.mark.asyncio
async def test_the_archive_action_falls_back_to_the_folder_holding_everything(
    migrated_db: DatabaseConnection,
) -> None:
    async with migrated_db.session() as session:
        account_id = await _account(session)
        all_mail = await _folder(session, account_id, "[Gmail]/All Mail", "all")
        label = await _folder(session, account_id, "Receipts")
        await session.commit()

    assert await _resolve_special_folder(account_id, "archive") == all_mail
    async with migrated_db.session() as session:
        await set_folder_role(session, label, "archive")
    assert await _resolve_special_folder(account_id, "archive") == label
    roles = await _roles(migrated_db, account_id)
    assert roles["all"] == all_mail


@pytest.mark.asyncio
async def test_the_folder_prefs_route_sets_a_role_through_the_same_rule(
    migrated_db: DatabaseConnection,
) -> None:
    async with migrated_db.session() as session:
        account_id = await _account(session)
        inbox = await _folder(session, account_id, "INBOX", "inbox")
        archive = await _folder(session, account_id, "Archive", "archive")
        label = await _folder(session, account_id, "Done")
        await session.commit()

    given = await update_folder_prefs(label, FolderPrefsUpdate(special_use_override="archive"))
    demoted = await update_folder_prefs(archive, FolderPrefsUpdate(is_visible=True))
    with pytest.raises(HTTPException) as refused:
        await update_folder_prefs(inbox, FolderPrefsUpdate(special_use_override=NO_ROLE))

    assert given.special_use == "archive"
    assert demoted.special_use is None
    assert refused.value.status_code == 400
    assert (await _roles(migrated_db, account_id))["inbox"] == inbox


@pytest.mark.asyncio
async def test_a_folder_the_server_gave_another_role_is_never_found_by_its_name(
    migrated_db: DatabaseConnection,
) -> None:
    async with migrated_db.session() as session:
        account_id = await _account(session)
        await _folder(session, account_id, "Trash", "junk")
        await session.commit()

    assert (await _roles(migrated_db, account_id))["trash"] is None

"""
The assistant's account, sending-address, folder and unified-view tools
against a real database: the folder list tells the model the same roles the
app shows, nothing of someone else's can be changed, and each change is
taken back by its undo.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from sqlalchemy import select, text

import mail_verdict.database  # noqa: F401 -- the auth/database import cycle resolves from this side
from mail_verdict.api.accounts import list_folders as api_list_folders
from mail_verdict.assistant.tools import accounts, mail
from mail_verdict.assistant.tools.common import NOT_FOUND, ToolRefusal
from mail_verdict.core.folder_roles import role_folder, set_folder_role
from mail_verdict.database.models import AccountPrefs, Identity, UnifiedView, UnifiedViewFolder
from tests.pg.test_assistant_tools_pg import World, world

__all__ = ["world"]


async def _folder(world: World, name: str, role: str | None) -> uuid.UUID:
    folder_id = uuid.uuid4()
    async with world.db.session() as session:
        await session.execute(
            text(
                "INSERT INTO folders (id, account_id, imap_name, special_use) "
                "VALUES (:id, :account, :name, :role)"
            ),
            {"id": folder_id, "account": world.account, "name": name, "role": role},
        )
    return folder_id


async def _role(world: World, role: str) -> uuid.UUID | None:
    async with world.db.session() as session:
        return await role_folder(session, world.account, role)


@pytest.mark.asyncio
async def test_the_folder_list_shows_the_roles_the_app_shows(world: World) -> None:
    all_mail = await _folder(world, "[Gmail]/All Mail", "all")
    async with world.db.session() as session:
        await set_folder_role(session, world.projects, "archive")

    listed = json.loads((await mail._list_folders(world.ctx(), mail.AccountOnlyArgs(
        account_id=str(world.account),
    ))).content)
    shown = {str(f.id): f.special_use for f in await api_list_folders(world.account)}

    assert {f["id"]: f["role"] for f in listed["folders"]} == shown
    assert shown[str(all_mail)] == "all" and shown[str(world.projects)] == "archive"
    assert listed["buttons"]["archive"] == str(world.projects)
    assert listed["buttons"]["archive_is_all_mail"] is False


@pytest.mark.asyncio
async def test_nothing_of_someone_elses_can_be_changed(world: World) -> None:
    ctx = world.ctx()
    attempts: list[Any] = [
        accounts._plan_account(ctx, accounts.ChangeAccountArgs(
            account_id=str(world.other_account), emoji="🦊",
        )),
        accounts._plan_address(ctx, accounts.ChangeSendingAddressArgs(
            action="add", account_id=str(world.other_account), address="x@example.org",
        )),
        accounts._plan_folder(ctx, accounts.ChangeFolderArgs(
            folder_id=str(world.other_inbox), visible=False,
        )),
        mail._plan_view(ctx, mail.ChangeViewArgs(
            action="create", name="Theirs", folder_ids=[str(world.other_inbox)],
        )),
    ]
    for attempt in attempts:
        with pytest.raises(ToolRefusal) as refused:
            await attempt
        assert str(refused.value) == NOT_FOUND


@pytest.mark.asyncio
async def test_a_folder_made_the_trash_waits_takes_the_role_and_undo_gives_it_back(
    world: World,
) -> None:
    trash = await _folder(world, "Deleted", "trash")
    args = accounts.ChangeFolderArgs(folder_id=str(world.projects), role="trash")

    plan = await accounts._plan_folder(world.ctx(), args)
    result = await accounts._run_folder(world.ctx(), args, None)

    assert plan.kind == "folder.role"
    assert await _role(world, "trash") == world.projects
    (receipt,) = result.receipts
    assert receipt.undo is not None
    assert await accounts._undo_folder(world.ctx(), receipt.undo)
    assert await _role(world, "trash") == trash


@pytest.mark.asyncio
async def test_an_icon_and_an_added_address_are_taken_back(world: World) -> None:
    icon = await accounts._run_account(world.ctx(), accounts.ChangeAccountArgs(
        account_id=str(world.account), emoji="📬",
    ), None)
    added = await accounts._run_address(world.ctx(), accounts.ChangeSendingAddressArgs(
        action="add", account_id=str(world.account), address="me@example.org", name="Me Myself",
    ), None)

    async with world.db.session() as session:
        assert (await session.get(AccountPrefs, world.account)).emoji == "📬"  # type: ignore[union-attr]
        names = (await session.scalars(
            select(Identity.display_name).where(Identity.account_id == world.account)
        )).all()
    assert names == ["Me Myself"]

    for result, undo in ((icon, accounts._undo_account), (added, accounts._undo_address)):
        (receipt,) = result.receipts
        assert receipt.undo is not None and await undo(world.ctx(), receipt.undo)
    async with world.db.session() as session:
        assert (await session.get(AccountPrefs, world.account)).emoji is None  # type: ignore[union-attr]
        assert not (await session.scalars(
            select(Identity.id).where(Identity.account_id == world.account)
        )).all()


@pytest.mark.asyncio
async def test_a_view_created_with_its_folders_and_a_folder_added_are_taken_back(
    world: World,
) -> None:
    name = f"Inbox {uuid.uuid4().hex[:6]}"
    made = await mail._run_view(world.ctx(), mail.ChangeViewArgs(
        action="create", name=name, folder_ids=[str(world.inbox)],
    ), None)
    async with world.db.session() as session:
        view_id = await session.scalar(select(UnifiedView.id).where(UnifiedView.name == name))
    added = await mail._run_view(world.ctx(), mail.ChangeViewArgs(
        action="add_folder", view_id=str(view_id), folder_ids=[str(world.projects)],
    ), None)

    async def members() -> set[uuid.UUID]:
        async with world.db.session() as session:
            return set((await session.scalars(
                select(UnifiedViewFolder.folder_id).where(UnifiedViewFolder.view_id == view_id)
            )).all())

    assert await members() == {world.inbox, world.projects}
    assert "Projects" in added.receipts[0].sentence
    (add_receipt,) = added.receipts
    assert add_receipt.undo is not None and await mail._undo_view(world.ctx(), add_receipt.undo)
    assert await members() == {world.inbox}
    (create_receipt,) = made.receipts
    assert create_receipt.undo is not None
    assert await mail._undo_view(world.ctx(), create_receipt.undo)
    async with world.db.session() as session:
        assert await session.get(UnifiedView, view_id) is None


@pytest.mark.asyncio
async def test_creating_the_archive_of_an_account_that_sweeps_to_the_glacier_waits(
    world: World,
) -> None:
    async with world.db.session() as session:
        await session.execute(
            text(
                "INSERT INTO account_prefs (account_id, glacier_auto_days) VALUES (:a, 90) "
                "ON CONFLICT (account_id) DO UPDATE SET glacier_auto_days = 90"
            ),
            {"a": world.account},
        )

    plan = await mail._plan_create_folder(world.ctx(), mail.CreateFolderArgs(
        account_id=str(world.account), name="Archive", role="archive",
    ))

    assert plan.kind == "folder.role"
    assert any("90 days" in w.text for w in plan.warnings)

"""
An event or contact deleted in another app arrives through sync, and the
assistant chips naming it turn missing in the chats of the DAV account's
owner -- whether or not the object's collection can still be read.
"""

from __future__ import annotations

import uuid

import pytest

from mail_verdict.assistant.store import mark_dav_chips_missing
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import AssistantChat, AssistantItem, DavAccountOwner
from mail_verdict.seal.keys import unsealed
from tests.helpers.mail_rows import insert_row, read_row
from tests.helpers.pipeline_pg import insert_user
from tests.helpers.sealed_pg import TEST_KEYS


async def _chat_naming(
    db: DatabaseConnection, user_id: uuid.UUID, chip_kind: str, ident: uuid.UUID,
) -> uuid.UUID:
    """A chat of `user_id` with one assistant text item holding one chip."""
    async with db.session() as session:
        chat_id, item_id = uuid.uuid4(), uuid.uuid4()
        await insert_row(
            session, AssistantChat, id=chat_id, user_id=user_id, starter_kind="blank",
            headline={"title": None, "preview": None},
        )
        await insert_row(
            session, AssistantItem, id=item_id, user_id=user_id, chat_id=chat_id, seq=1,
            version=1, kind="assistant_text",
            payload={
                "text": "[[chip:0]]",
                "chips": [{"kind": chip_kind, "id": str(ident), "label": "Thing"}],
            },
        )
    return item_id


async def _missing(db: DatabaseConnection, item_id: uuid.UUID, user_id: uuid.UUID) -> bool:
    async with db.session() as session:
        item = await read_row(session, AssistantItem, item_id, "payload", user_id=user_id)
    return bool(item.payload["chips"][0].get("missing", False))


async def _owned_dav_account(db: DatabaseConnection) -> tuple[uuid.UUID, uuid.UUID]:
    user_id = await insert_user(db)
    dav_account_id = uuid.uuid4()
    async with db.session() as session:
        session.add(DavAccountOwner(dav_account_id=dav_account_id, user_id=user_id))
    return user_id, dav_account_id


class TestDeletedElsewhere:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("collection_kind", "chip_kind"), [("calendar", "event"), ("addressbook", "contact")],
    )
    async def test_the_owners_chip_turns_missing(
        self, migrated_db: DatabaseConnection, collection_kind: str, chip_kind: str,
    ) -> None:
        user_id, dav_account_id = await _owned_dav_account(migrated_db)
        gone, kept = uuid.uuid4(), uuid.uuid4()
        gone_item = await _chat_naming(migrated_db, user_id, chip_kind, gone)
        kept_item = await _chat_naming(migrated_db, user_id, chip_kind, kept)
        stranger = await insert_user(migrated_db)
        stranger_item = await _chat_naming(migrated_db, stranger, chip_kind, gone)

        with unsealed(TEST_KEYS.ring_of_everything(user_id)):
            await mark_dav_chips_missing(migrated_db, dav_account_id, collection_kind, gone)

        assert await _missing(migrated_db, gone_item, user_id)
        assert not await _missing(migrated_db, kept_item, user_id)
        assert not await _missing(migrated_db, stranger_item, stranger)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("chip_kind", ["event", "contact"])
    async def test_a_vanished_collection_still_marks_the_chip(
        self, migrated_db: DatabaseConnection, chip_kind: str,
    ) -> None:
        user_id, dav_account_id = await _owned_dav_account(migrated_db)
        gone = uuid.uuid4()
        item = await _chat_naming(migrated_db, user_id, chip_kind, gone)

        with unsealed(TEST_KEYS.ring_of_everything(user_id)):
            await mark_dav_chips_missing(migrated_db, dav_account_id, None, gone)

        assert await _missing(migrated_db, item, user_id)

    @pytest.mark.asyncio
    async def test_an_account_without_an_owner_marks_nothing(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        gone = uuid.uuid4()
        user_id = await insert_user(migrated_db)
        item = await _chat_naming(migrated_db, user_id, "event", gone)

        await mark_dav_chips_missing(migrated_db, uuid.uuid4(), "calendar", gone)

        assert not await _missing(migrated_db, item, user_id)

"""
Sealed mail against a real database, from outside the codec: what the stored
rows contain, what somebody without the keys gets, and what the sync triggers
make of a value that was sealed again.

Each refusal is asserted by its own class: "nothing readable came back" is
also true of a query that found no row.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, text, update

from mail_verdict.api.locked import answer_locked
from mail_verdict.api.mails import get_message, get_thread, router
from mail_verdict.auth.principal import OWNER_USER_ID
from mail_verdict.auth.scope import Scope
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Attachment, Message, Verdict, VerdictSource
from mail_verdict.database.repository import VerdictRepository
from mail_verdict.glacier.operations import copy_message, verify_message
from mail_verdict.seal.errors import (
    ForeignValue,
    NoKeysBound,
    PersonLocked,
    SealBroken,
    SealedExpression,
)
from tests.helpers.auth import act_as, user_scope
from tests.helpers.mail_rows import insert_row
from tests.helpers.pipeline_pg import insert_user, own_account
from tests.helpers.sealed_pg import TEST_KEYS
from tests.pg.test_glacier_operations_pg import _seed_ready_message
from tests.pg.test_pipeline_runner import (
    _seed_account_and_folders,
)

# A value of the right form under a key nobody in the test holds.
_ANOTHER_KEYS = (
    "envelope = '\\xa55e01'::bytea || '\\x0101010101010101'::bytea || repeat('x', 40)::bytea"
)

# Text that occurs nowhere else in the database.
_MARKER = "Zwiebelkuchenrezept"


async def _seed_mail(db: DatabaseConnection, user_id: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    """One message with an attachment on a new account of the user's, every
    content column carrying the marker. Returns (account_id, message_id)."""
    message_id = uuid.uuid4()
    async with db.session() as session:
        account_id, inbox_id, _junk = await _seed_account_and_folders(session)
        await insert_row(
            session, Message, id=message_id, account_id=account_id, folder_id=inbox_id,
            imap_uid=1, thread_id=uuid.uuid4(), message_id=f"<{_MARKER}.{message_id}@example.com>",
            subject=f"{_MARKER} viagra", from_addr=f"{_MARKER}@example.com",
            to_addrs=[f"{_MARKER}@example.com"], cc_addrs=[_MARKER], bcc_addrs=[_MARKER],
            reply_to=_MARKER, in_reply_to=_MARKER, references=[_MARKER],
            body_text=_MARKER * 40, body_html=f"<p>{_MARKER}</p>",
            raw_headers={"return-path": f"<{_MARKER}@example.com>"},
            raw_source=_MARKER.encode() * 40, received_at=datetime.now(timezone.utc),
            size_bytes=1024, is_seen=False,
        )
        await insert_row(
            session, Attachment, id=uuid.uuid4(), message_id=message_id,
            filename=f"{_MARKER}.pdf", content_type="application/pdf",
            content_id=f"<{_MARKER}>", data=_MARKER.encode() * 40,
        )
    await own_account(db, account_id, user_id)
    return account_id, message_id


@pytest_asyncio.fixture()
async def person(migrated_db: DatabaseConnection) -> uuid.UUID:
    return await insert_user(migrated_db)


async def _holds_marker(db: DatabaseConnection, table: str, account_id: uuid.UUID) -> bool:
    """Whether the marker is readable anywhere in the account's rows of a
    table, looked for the way someone with SQL access would: in the row's text,
    and in the bytes behind each bytea's hex."""
    async with db.session() as session:
        rows = (await session.execute(text(
            f"SELECT to_jsonb(t)::text FROM {table} t WHERE account_id = :a"
        ), {"a": account_id})).scalars().all()
    assert rows, f"no row of {table} to look at"
    return any(_MARKER in row or _MARKER.encode().hex() in row for row in rows)


class TestWhatIsStored:
    @pytest.mark.asyncio
    async def test_no_content_is_readable_in_the_rows_mail_and_verdicts_leave(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        account_id, message_id = await _seed_mail(migrated_db, OWNER_USER_ID)
        scope = await Scope.for_account_owner(migrated_db, account_id)
        with scope.unsealed():
            await VerdictRepository(migrated_db).create_verdict(
                message_id, account_id, True, VerdictSource.AI, reasoning=_MARKER,
            )
            async with migrated_db.session() as session:
                verdict = (await session.execute(
                    select(Verdict).where(Verdict.mail_id == message_id)
                )).scalar_one()
        assert (verdict.from_addr, verdict.reasoning) == (f"{_MARKER}@example.com", _MARKER)

        assert not await _holds_marker(migrated_db, "messages", account_id)
        assert not await _holds_marker(migrated_db, "verdicts", account_id)


class TestWithoutKeys:
    @pytest.mark.asyncio
    async def test_code_with_no_scope_is_refused(
        self, migrated_db: DatabaseConnection, person: uuid.UUID,
    ) -> None:
        _, message_id = await _seed_mail(migrated_db, person)
        with pytest.raises(NoKeysBound):
            await get_message(message_id)
        with pytest.raises(NoKeysBound):
            await get_thread(message_id)
        async with migrated_db.session() as session:
            with pytest.raises(NoKeysBound):
                await session.scalar(select(Message.id).where(Message.message_id == "<a@b>"))

    @pytest.mark.asyncio
    async def test_a_locked_person_is_refused_and_their_mail_comes_back_after_unlock(
        self, migrated_db: DatabaseConnection, person: uuid.UUID,
    ) -> None:
        _, message_id = await _seed_mail(migrated_db, person)
        TEST_KEYS.lock(person)
        with (await Scope.for_user(migrated_db, person)).unsealed(), pytest.raises(PersonLocked):
            await get_message(message_id)
        TEST_KEYS.unlock(person)
        with (await Scope.for_user(migrated_db, person)).unsealed():
            assert (await get_message(message_id)).subject == f"{_MARKER} viagra"

    @pytest.mark.asyncio
    async def test_another_persons_row_does_not_open_when_no_check_ran(
        self, migrated_db: DatabaseConnection, person: uuid.UUID,
    ) -> None:
        """The endpoint function is called directly, past the ownership check
        its route makes: the keys alone have to refuse."""
        _, theirs = await _seed_mail(migrated_db, person)
        stranger = await insert_user(migrated_db)
        await _seed_mail(migrated_db, stranger)
        with (await Scope.for_user(migrated_db, stranger)).unsealed():
            with pytest.raises(ForeignValue):
                await get_message(theirs)
            async with migrated_db.session() as session:
                with pytest.raises(ForeignValue):
                    (await session.execute(select(Message.envelope))).all()

    def test_a_request_of_a_locked_person_gets_no_content(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        app = FastAPI()
        answer_locked(app)
        app.include_router(router)
        with TestClient(app, raise_server_exceptions=False) as client:
            person = client.portal.call(insert_user, migrated_db)
            account_id, message_id = client.portal.call(_seed_mail, migrated_db, person)
            act_as(app, user_scope(person, [account_id]))
            opened = client.get(f"/messages/{message_id}")
            assert opened.status_code == 200 and _MARKER in opened.text
            TEST_KEYS.lock(person)
            locked = client.get(f"/messages/{message_id}")
            assert (locked.status_code, locked.json()) == (423, {"detail": "locked"})


class TestTampering:
    @pytest.mark.asyncio
    async def test_readable_text_and_moved_values_are_refused(
        self, migrated_db: DatabaseConnection, person: uuid.UUID,
    ) -> None:
        _, message_id = await _seed_mail(migrated_db, person)
        with (await Scope.for_user(migrated_db, person)).unsealed():
            for assignment, error in (
                ("envelope = body_text", SealBroken), (_ANOTHER_KEYS, ForeignValue),
            ):
                async with migrated_db.session() as session:
                    await session.execute(
                        text(f"UPDATE messages SET {assignment} WHERE id = :id"),
                        {"id": message_id},
                    )
                with pytest.raises(error):
                    await get_message(message_id)

    @pytest.mark.asyncio
    async def test_a_copy_whose_digest_is_right_but_whose_bytes_are_not_is_never_verified(
        self, migrated_db: DatabaseConnection, owner_keys: None,
    ) -> None:
        """The digest was taken over, so SQL finds nothing wrong; only opening the copy does."""
        _, _, message_id = await _seed_ready_message(migrated_db)
        outcome = await copy_message(migrated_db, message_id)
        async with migrated_db.session() as session:
            await session.execute(text(
                "UPDATE glacier_messages SET raw_source = set_byte(raw_source, 40, 0) || '\\x00' "
                "WHERE id = :id"
            ), {"id": outcome.glacier_id})
        assert outcome.glacier_id is not None
        assert await verify_message(migrated_db, outcome.glacier_id) is False


@pytest.mark.asyncio
async def test_an_update_of_sealed_columns_reaches_the_database_and_the_loaded_row(
    migrated_db: DatabaseConnection, person: uuid.UUID,
) -> None:
    _, message_id = await _seed_mail(migrated_db, person)
    with (await Scope.for_user(migrated_db, person)).unsealed():
        async with migrated_db.session() as session:
            loaded = await session.get_one(Message, message_id)
            assert loaded.body_text == _MARKER * 40
            await session.execute(
                update(Message).where(Message.id == message_id, Message.body_html.is_not(None))
                .values(body_text="another text", body_html=None)
            )
            assert (loaded.body_text, loaded.body_html) == ("another text", None)
        async with migrated_db.session() as session:
            read = (await session.execute(
                select(Message.body_text, Message.body_html).where(Message.id == message_id)
            )).one()
    assert tuple(read) == ("another text", None)


@pytest.mark.asyncio
async def test_a_text_query_that_forgot_its_columns_cannot_pass_ciphertext_on(
    migrated_db: DatabaseConnection, person: uuid.UUID,
) -> None:
    _, message_id = await _seed_mail(migrated_db, person)
    async with migrated_db.session() as session:
        raw = await session.scalar(
            text("SELECT raw_source FROM messages WHERE id = :id"), {"id": message_id},
        )
        with pytest.raises(SealedExpression):
            f"{raw}"
        with pytest.raises(Exception, match="without being opened"):
            await session.execute(
                text("UPDATE outbox SET draft = :raw WHERE false"), {"raw": raw},
            )

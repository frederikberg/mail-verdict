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
from sqlalchemy import select, text

from mail_verdict.api.mails import get_message, get_thread, router
from mail_verdict.auth.principal import OWNER_USER_ID
from mail_verdict.auth.scope import Scope
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Attachment, Message, PipelineRun, Verdict
from mail_verdict.database.repository import AccountPrefsRepository
from mail_verdict.glacier.operations import copy_message, verify_message
from mail_verdict.pipeline.enqueue import _reconcile_once
from mail_verdict.seal.errors import (
    ForeignValue,
    NoKeysBound,
    NotSealed,
    PersonLocked,
    SealBroken,
    SealedExpression,
)
from mail_verdict.settings.service import SettingsService
from tests.helpers.auth import act_as, user_scope
from tests.helpers.pipeline_pg import insert_user, own_account
from tests.helpers.sealed_pg import TEST_KEYS, insert_sealed
from tests.pg.test_glacier_operations_pg import _seed_ready_message
from tests.pg.test_pipeline_runner import (
    _enqueue_and_run,
    _make_runner,
    _seed_account_and_folders,
)

# Text that occurs nowhere else in the database.
_MARKER = "Zwiebelkuchenrezept"


async def _seed_mail(db: DatabaseConnection, user_id: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    """One message with an attachment on a new account of the user's, every
    content column carrying the marker. Returns (account_id, message_id)."""
    message_id = uuid.uuid4()
    async with db.session() as session:
        account_id, inbox_id, _junk = await _seed_account_and_folders(session)
        await insert_sealed(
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
        await insert_sealed(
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
    async def test_no_content_is_readable_in_the_rows_mail_and_its_processing_leave(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        account_id, message_id = await _seed_mail(migrated_db, OWNER_USER_ID)
        await AccountPrefsRepository(migrated_db).update(account_id, spam_enabled=True)
        runner = await _make_runner(migrated_db)
        await _enqueue_and_run(
            runner, migrated_db, account_id=account_id, mail_id=message_id, msg_key="sha256:none",
        )
        scope = await Scope.for_account_owner(migrated_db, account_id)
        async with migrated_db.session() as session:
            with scope.unsealed():
                verdict = (await session.execute(
                    select(Verdict).where(Verdict.mail_id == message_id)
                )).scalar_one()
                trace = await session.scalar(
                    select(PipelineRun.trace).where(PipelineRun.message_id == message_id)
                )
        assert verdict.from_addr == f"{_MARKER}@example.com" and trace

        assert not await _holds_marker(migrated_db, "messages", account_id)
        # What stays readable is msg_key, which is the Message-ID itself.
        async with migrated_db.session() as session:
            leaks = (await session.execute(text(
                "SELECT key FROM verdicts v, jsonb_each_text(to_jsonb(v)) "
                "WHERE account_id = :a AND value LIKE :m"
            ), {"a": account_id, "m": f"%{_MARKER}%"})).scalars().all()
        assert leaks == ["msg_key"]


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
                    (await session.execute(select(Message.subject))).all()

    def test_a_request_of_a_locked_person_gets_no_content(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        app = FastAPI()
        app.include_router(router)
        with TestClient(app, raise_server_exceptions=False) as client:
            person = client.portal.call(insert_user, migrated_db)
            account_id, message_id = client.portal.call(_seed_mail, migrated_db, person)
            act_as(app, user_scope(person, [account_id]))
            opened = client.get(f"/messages/{message_id}")
            assert opened.status_code == 200 and _MARKER in opened.text
            TEST_KEYS.lock(person)
            locked = client.get(f"/messages/{message_id}")
            assert locked.status_code == 500 and _MARKER not in locked.text


@pytest.mark.asyncio
async def test_a_locked_persons_queued_run_waits_without_spending_an_attempt(
    migrated_db: DatabaseConnection,
) -> None:
    account_id, message_id = await _seed_mail(migrated_db, OWNER_USER_ID)
    runner = await _make_runner(migrated_db)
    TEST_KEYS.lock(OWNER_USER_ID)
    try:
        row = await _enqueue_and_run(
            runner, migrated_db, account_id=account_id, mail_id=message_id, msg_key="sha256:none",
        )
    finally:
        TEST_KEYS.unlock(OWNER_USER_ID)
    async with migrated_db.session() as session:
        after = (await session.execute(text(
            "SELECT status, attempts, next_attempt_at > now() AS later, last_error "
            "FROM pipeline_runs WHERE id = :id"
        ), {"id": row["id"]})).one()
        await session.execute(
            text("DELETE FROM pipeline_runs WHERE id = :id"), {"id": row["id"]},
        )
    assert tuple(after) == ("pending", 0, True, None)


class TestTampering:
    @pytest.mark.asyncio
    async def test_readable_text_and_moved_values_are_refused(
        self, migrated_db: DatabaseConnection, person: uuid.UUID,
    ) -> None:
        _, message_id = await _seed_mail(migrated_db, person)
        with (await Scope.for_user(migrated_db, person)).unsealed():
            for assignment, error in (
                ("subject = body_text", SealBroken), ("subject = 'Pay here'::bytea", NotSealed),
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
        """The digest and the checksum were both taken over, so SQL finds
        nothing wrong; only opening the copy does."""
        _, _, message_id = await _seed_ready_message(migrated_db)
        outcome = await copy_message(migrated_db, message_id)
        async with migrated_db.session() as session:
            await session.execute(text(
                "UPDATE glacier_messages SET raw_source = set_byte(raw_source, 40, 0) || '\\x00', "
                "content_sha256 = sha256(set_byte(raw_source, 40, 0) || '\\x00') WHERE id = :id"
            ), {"id": outcome.glacier_id})
        assert outcome.glacier_id is not None
        assert await verify_message(migrated_db, outcome.glacier_id) is False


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
                text("UPDATE outbox SET raw_source = :raw WHERE false"), {"raw": raw},
            )


class TestWritingTheSameContentAgain:
    """What the sync service's own triggers see. `updated_at` is what the
    phones' contact and change feeds are paged by."""

    @staticmethod
    async def _update(db: DatabaseConnection, message_id: uuid.UUID, sql: str) -> tuple[bool, bool]:
        """Run an UPDATE; (whether updated_at moved, whether subject's bytes did)."""
        read = text("SELECT updated_at, sha256(subject) FROM messages WHERE id = :id")
        async with db.session() as session:
            before = (await session.execute(read, {"id": message_id})).one()
        async with db.session() as session:
            account_id = await session.scalar(
                select(Message.account_id).where(Message.id == message_id)
            )
            assert account_id is not None
            key = TEST_KEYS.account_key(account_id)
            params = {
                "id": message_id,
                "again": key.seal(f"{_MARKER} viagra".encode(), "message.subject"),
                "digest": key.blind_hash(_MARKER.encode() * 40, "message.raw_source", 32),
            }
            await session.execute(
                text(sql), {name: value for name, value in params.items() if f":{name}" in sql},
            )
        async with db.session() as session:
            after = (await session.execute(read, {"id": message_id})).one()
        return before[0] != after[0], before[1] != after[1]

    @pytest.mark.asyncio
    async def test_an_unconditional_write_moves_updated_at_and_a_digest_condition_stops_it(
        self, migrated_db: DatabaseConnection, person: uuid.UUID,
    ) -> None:
        _, message_id = await _seed_mail(migrated_db, person)
        blind = "UPDATE messages SET subject = :again WHERE id = :id"
        assert await self._update(migrated_db, message_id, blind) == (True, True)
        conditional = blind + " AND raw_source_digest IS DISTINCT FROM :digest"
        assert await self._update(migrated_db, message_id, conditional) == (False, False)

    @pytest.mark.asyncio
    async def test_the_orm_does_not_seal_an_unchanged_attribute_again(
        self, migrated_db: DatabaseConnection, person: uuid.UUID,
    ) -> None:
        account_id, message_id = await _seed_mail(migrated_db, person)
        scope = await Scope.for_user(migrated_db, person)
        with scope.unsealed(account_id):
            async with migrated_db.session() as session:
                message = await session.get_one(Message, message_id)
                message.subject = f"{_MARKER} viagra"
                assert not session.is_modified(message)
                await session.flush()
        async with migrated_db.session() as session:
            moved = await session.scalar(text(
                "SELECT updated_at > created_at + interval '1 microsecond' "
                "FROM messages WHERE id = :id"
            ), {"id": message_id})
        assert moved is False


@pytest.mark.asyncio
async def test_a_pass_over_everybodys_mail_opens_each_persons_and_leaves_the_locked(
    migrated_db: DatabaseConnection, person: uuid.UUID,
) -> None:
    """The reconciliation pass finds two people's mail in one query. Each is
    enqueued with their own keys; the locked one's waits for a later pass."""
    other = await insert_user(migrated_db)
    settings = SettingsService(migrated_db)
    await settings.load()
    model = str(settings.get("semantic")["model"])
    seeded = {}
    for user in (person, other):
        account_id, message_id = await _seed_mail(migrated_db, user)
        seeded[user] = message_id
        async with migrated_db.session() as session:
            await session.execute(text(
                "INSERT INTO pipeline_folder_state (folder_id, account_id, backfill_completed_at) "
                "SELECT folder_id, account_id, now() - interval '1 hour' FROM messages "
                "WHERE id = :m"
            ), {"m": message_id})
            await session.execute(text(
                "INSERT INTO message_embeddings (account_id, msg_key, message_id, model, status) "
                "VALUES (:a, :k, :m, :model, 'failed')"
            ), {"a": account_id, "k": str(message_id), "m": message_id, "model": model})

    async def enqueued() -> set[uuid.UUID]:
        async with migrated_db.session() as session:
            return set((await session.execute(
                select(PipelineRun.message_id).where(PipelineRun.message_id.in_(seeded.values()))
            )).scalars())

    TEST_KEYS.lock(other)
    try:
        await _reconcile_once(migrated_db, settings)
        assert await enqueued() == {seeded[person]}
    finally:
        TEST_KEYS.unlock(other)
    await _reconcile_once(migrated_db, settings)
    assert await enqueued() == set(seeded.values())
    async with migrated_db.session() as session:
        await session.execute(
            text("DELETE FROM pipeline_runs WHERE message_id = ANY(:m)"),
            {"m": list(seeded.values())},
        )

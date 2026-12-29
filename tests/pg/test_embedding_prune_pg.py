"""
Changing the embedding model: a person's search goes on with the vectors of the
model before until all their mail has been tried with the new one, then moves
over by itself, and only then are the old vectors deleted -- if the
configuration says so.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import text

from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import MessageEmbedding
from mail_verdict.embeddings.repository import EmbeddingRepository
from mail_verdict.embeddings.search import semantic_search
from mail_verdict.embeddings.vectors import pack
from mail_verdict.search.client import MailFilter, ask_about_mail
from tests.helpers.auth import user_scope
from tests.helpers.mail_rows import insert_row, set_owner
from tests.helpers.sealed_pg import TEST_KEYS
from tests.helpers.search_files import SearchFiles
from tests.pg.test_message_embeddings import (
    _QUERY_VECTOR,
    _seed_account_and_folder,
    _seed_message,
    _unique_model,
)

pytestmark = pytest.mark.usefixtures("owner_keys")


class _Person:
    """Somebody with two messages."""

    def __init__(self, db: DatabaseConnection) -> None:
        self.db, self.user_id = db, uuid.uuid4()
        self.mail: list[uuid.UUID] = []

    async def make(self) -> _Person:
        async with self.db.session() as session:
            await session.execute(
                text("INSERT INTO users (id, display_name, content_version) VALUES (:id, 'P', 1)"),
                {"id": self.user_id},
            )
            self.account_id, folder_id = await _seed_account_and_folder(session)
            await set_owner(session, self.account_id, self.user_id)
            self.mail = [
                await _seed_message(
                    session, account_id=self.account_id, folder_id=folder_id, subject=f"m{day}",
                    received_at=datetime(2026, 1, day, tzinfo=UTC),
                ) for day in (1, 2)
            ]
        self.scope = user_scope(self.user_id, [self.account_id])
        TEST_KEYS.vault_of(self.user_id)
        return self

    async def embed(self, mail_id: uuid.UUID, model: str, *, status: str = "done") -> None:
        async with self.db.session() as session:
            await insert_row(
                session, MessageEmbedding, id=uuid.uuid4(), user_id=self.user_id,
                account_id=self.account_id, msg_key=str(mail_id), message_id=mail_id, model=model,
                status=status, embedding=pack(_QUERY_VECTOR) if status == "done" else None,
            )

    async def model(self) -> str:
        found = await ask_about_mail(self.db, self.scope, "model", MailFilter())
        assert found.answer is not None
        return str(found.answer["model"])

    async def found_with(self, model: str) -> set[uuid.UUID]:
        page = await semantic_search(
            self.db, self.scope, query_vector=_QUERY_VECTOR, model=model,
        )
        return {hit.message.id for hit in page.hits}

    async def rows(self) -> dict[str, int]:
        async with self.db.session() as session:
            rows = await session.execute(
                text(
                    "SELECT model, count(*) AS n FROM message_embeddings "
                    "WHERE account_id = :a GROUP BY model"
                ),
                {"a": self.account_id},
            )
            return {row.model: row.n for row in rows}


@pytest.mark.parametrize("prune", [True, False])
@pytest.mark.asyncio
async def test_a_search_moves_over_when_all_of_a_persons_mail_is_ready(
    migrated_db: DatabaseConnection, search_files: SearchFiles, prune: bool,
) -> None:
    before, wanted = _unique_model(), _unique_model()
    await search_files.embed_with(wanted, before)
    search_files.writer._prune = prune
    person = await _Person(migrated_db).make()
    for mail_id in person.mail:
        await person.embed(mail_id, before)
    await person.embed(person.mail[0], wanted)

    # Half of it is not enough: everything is still found with the model before.
    assert await person.model() == before
    assert await person.found_with(before) == set(person.mail)
    assert await person.rows() == {before: 2, wanted: 1}

    await person.embed(person.mail[1], wanted)
    assert await person.model() == wanted
    assert await person.found_with(wanted) == set(person.mail)
    # What a search asks that was embedded with the model before.
    assert await person.found_with(before) == set()
    assert await person.rows() == ({wanted: 2} if prune else {before: 2, wanted: 2})


@pytest.mark.asyncio
async def test_it_moves_over_without_anything_else_happening_in_the_account(
    migrated_db: DatabaseConnection, search_files: SearchFiles, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("mail_verdict.search.writer._MODEL_CHECK_SECONDS", 0.2)
    before, wanted = _unique_model(), _unique_model()
    await search_files.embed_with(before)
    person = await _Person(migrated_db).make()
    for mail_id in person.mail:
        await person.embed(mail_id, before)
    search_files.follows = False
    await search_files.writer.start()
    try:
        await _until(person, before)
        search_files.settings.semantic |= {"model": wanted, "active_model": before}
        for mail_id in person.mail:
            await person.embed(mail_id, wanted)
        await _until(person, wanted)
        async with asyncio.timeout(30):
            while await person.found_with(wanted) != set(person.mail):
                await asyncio.sleep(0.1)
    finally:
        await search_files.writer.stop()


async def _until(person: _Person, model: str) -> None:
    async with asyncio.timeout(60):
        while True:
            found = await ask_about_mail(person.db, person.scope, "model", MailFilter())
            if found.answer is not None and found.answer["model"] == model:
                return
            await asyncio.sleep(0.1)


@pytest.mark.asyncio
async def test_only_rows_of_models_not_kept_go_and_a_claimed_one_stays(
    migrated_db: DatabaseConnection,
) -> None:
    kept, old = _unique_model(), _unique_model()
    person, other = await _Person(migrated_db).make(), await _Person(migrated_db).make()
    for somebody in (person, other):
        await somebody.embed(somebody.mail[0], kept)
        await somebody.embed(somebody.mail[0], old)
        await somebody.embed(somebody.mail[1], old, status="claimed")

    deleted = await EmbeddingRepository(migrated_db).prune_models_other_than(
        {kept}, [person.account_id], batch_size=1,
    )

    assert deleted == 1
    assert await person.rows() == {kept: 1, old: 1}
    assert await other.rows() == {kept: 1, old: 2}

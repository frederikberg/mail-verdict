"""
What the database itself refuses, whatever the application does: a second
default identity, one address twice on an account, a state no code handles.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import (
    Alert,
    Base,
    CircuitBreakerState,
    GlacierMessage,
    Identity,
    ImageException,
    ImageExceptionType,
    MessageEmbedding,
    PipelineRun,
    QueueState,
)
from mail_verdict.seal.keys import unsealed
from tests.helpers.mail_rows import insert_row
from tests.helpers.sealed_pg import TEST_KEYS

pytestmark = pytest.mark.asyncio


def _alert() -> dict[str, Any]:
    return {
        "id": uuid.uuid4(), "kind": "mail", "dedupe_key": uuid.uuid4().hex,
        "deliver_at": datetime.now(timezone.utc),
    }


def _embedding() -> dict[str, Any]:
    return {"account_id": uuid.uuid4(), "msg_key": "m", "model": "model"}


def _run() -> dict[str, Any]:
    return {
        "account_id": uuid.uuid4(), "msg_key": "m", "dedup_key": "live", "origin": "live",
    }


def _archived() -> dict[str, Any]:
    return {"account_id": uuid.uuid4(), "folder_id": uuid.uuid4(), "thread_id": uuid.uuid4()}


def _queue() -> dict[str, Any]:
    return {"name": uuid.uuid4().hex}


_REFUSED_VALUES: list[tuple[str, type[Base], Any, dict[str, Any]]] = [
    ("ck_alerts_kind", Alert, _alert, {"kind": "unheard_of"}),
    ("ck_circuit_breakers_state", CircuitBreakerState, _queue, {"state": "half_open"}),
    ("ck_queue_state_state", QueueState, _queue, {"state": "stopped"}),
    ("ck_queue_state_concurrency", QueueState, _queue, {"concurrency": -1}),
    ("ck_message_embeddings_status", MessageEmbedding, _embedding, {"status": "lost"}),
    (
        "ck_message_embeddings_content_level", MessageEmbedding, _embedding,
        {"content_level": "half"},
    ),
    ("ck_message_embeddings_done_has_vector", MessageEmbedding, _embedding, {"status": "done"}),
    ("ck_pipeline_run_status", PipelineRun, _run, {"status": "lost"}),
    ("ck_pipeline_run_origin", PipelineRun, _run, {"origin": "elsewhere"}),
    ("ck_glacier_messages_state", GlacierMessage, _archived, {"state": "melted"}),
    ("ck_alerts_recurrence_id", Alert, _alert, {"recurrence_id": "Anna's birthday"}),
]


@pytest.mark.parametrize(
    ("constraint", "model", "row", "wrong"), _REFUSED_VALUES,
    ids=[case[0] for case in _REFUSED_VALUES],
)
async def test_a_value_no_code_handles_is_refused(
    migrated_db: DatabaseConnection,
    constraint: str,
    model: type[Base],
    row: Any,
    wrong: dict[str, Any],
) -> None:
    with pytest.raises(IntegrityError, match=f'"{constraint}"'):
        async with migrated_db.session() as session:
            await insert_row(session, model, **(row() | wrong))


@pytest.mark.parametrize(
    ("constraint", "second"),
    [
        ("uq_identities_default", {"email": "other@example.com", "is_default": True}),
        ("uq_identities_account_email", {"email": "SAM@Example.com"}),
    ],
)
async def test_an_account_has_one_default_and_each_address_once(
    migrated_db: DatabaseConnection, constraint: str, second: dict[str, Any],
) -> None:
    account_id = uuid.uuid4()
    async with migrated_db.session() as session:
        await insert_row(
            session, Identity, account_id=account_id, email="sam@example.com", is_default=True,
        )
    with pytest.raises(IntegrityError, match=f'"{constraint}"'):
        async with migrated_db.session() as session:
            await insert_row(session, Identity, account_id=account_id, **second)


async def test_changing_an_address_to_one_the_account_has_is_refused(
    migrated_db: DatabaseConnection,
) -> None:
    account_id = uuid.uuid4()
    async with migrated_db.session() as session:
        await insert_row(session, Identity, account_id=account_id, email="sam@example.com")
        other = await insert_row(
            session, Identity, account_id=account_id, email="alias@example.com",
        )
    with pytest.raises(IntegrityError, match='"uq_identities_account_email"'):
        with unsealed(TEST_KEYS.ring_of_everything()):
            async with migrated_db.session() as session:
                identity = await session.scalar(select(Identity).where(Identity.id == other))
                assert identity is not None
                identity.email = "Sam@example.com"


async def test_an_image_exception_is_listed_once(migrated_db: DatabaseConnection) -> None:
    exception = {
        "account_id": uuid.uuid4(), "exception_type": ImageExceptionType.DOMAIN,
        "value": "example.com",
    }
    async with migrated_db.session() as session:
        await insert_row(session, ImageException, **exception)
    with pytest.raises(IntegrityError, match='"uq_image_exception"'):
        async with migrated_db.session() as session:
            await insert_row(session, ImageException, **exception)

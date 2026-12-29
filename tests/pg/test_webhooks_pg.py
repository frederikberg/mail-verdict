"""
The webhook queue against a real database and a local HTTP stub: one POST
of the unmodified raw bytes with the resolved secret header, each response
class (2xx final, 5xx retried then final, 4xx not retried, exhausted retries
alerting), a mail never queued twice, a failed delivery re-queued by hand,
and the backfill sending existing mail oldest first exactly once.
"""

from __future__ import annotations

import itertools
import json
import socket
import threading
import time
import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.auth.principal import OWNER_USER_ID
from mail_verdict.config.loader import WebhooksConfig
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Account, Alert, Folder, Message, WebhookDelivery
from mail_verdict.pipeline.contracts import StageDefinition, Webhook
from mail_verdict.pipeline.effect_codec import parse_effect
from mail_verdict.pipeline.effects import apply_effects
from mail_verdict.pipeline.message_view import load_message_view
from mail_verdict.push import endpoint_guard
from mail_verdict.queue.work_queue import WorkQueue
from mail_verdict.queue.worker_loop import run_claimed
from mail_verdict.settings.secret_store import SecretRepository
from mail_verdict.webhooks import repository
from mail_verdict.webhooks.backfill import BACKFILL_PRIORITY, backfill_webhook
from mail_verdict.webhooks.oauth import ClientTokenCache
from mail_verdict.webhooks.worker import fail_exhausted_deliveries, handle_delivery
from tests.helpers.auth import owner_scope
from tests.helpers.mail_rows import insert_row
from tests.helpers.orders_pg import keys_of
from tests.helpers.pipeline_pg import act_for, insert_user, own_account
from tests.helpers.sealed_pg import TEST_KEYS

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("owner_keys")]

_TOKEN = "tok-NOT-A-REAL-TOKEN-1234"
_NOW = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
_uid = itertools.count(1)
_RAW = b"From: kitchen@example.com\r\nSubject: Guten Appetit\r\n\r\nSchnitzel \xc3\xa4\x00\xff\r\n"


class _Stub:
    """Records every request and answers from a scripted status list."""

    def __init__(
        self, statuses: list[int], delay: float = 0.0, *, address: str = "127.0.0.1",
        location: str | None = None,
    ) -> None:
        self.statuses = list(statuses)
        self.requests: list[dict[str, Any]] = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", 0))
                stub.requests.append({
                    "path": self.path, "headers": dict(self.headers.items()),
                    "body": self.rfile.read(length),
                })
                time.sleep(delay)
                status = stub.statuses.pop(0) if len(stub.statuses) > 1 else stub.statuses[0]
                self.send_response(status)
                if location is not None:
                    self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args: object) -> None:
                return

        self._server = ThreadingHTTPServer((address, 0), Handler)
        self.url = f"http://{address}:{self._server.server_address[1]}/api/canteen/mails"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture()
def stub_factory() -> Iterator[Any]:
    stubs: list[_Stub] = []

    def make(statuses: list[int], delay: float = 0.0, **options: Any) -> _Stub:
        stubs.append(_Stub(statuses, delay, **options))
        return stubs[-1]

    yield make
    for s in stubs:
        s.close()


def _cfg(max_attempts: int = 3, request_timeout_seconds: float = 5) -> WebhooksConfig:
    return WebhooksConfig(
        request_timeout_seconds=request_timeout_seconds, max_attempts=max_attempts,
        base_delay_seconds=0, max_delay_seconds=0, max_body_bytes=1_000_000,
        poll_interval_seconds=0.1, lease_seconds=60, token_refresh_margin_seconds=30,
    )


def _effect(url: str, name: str = "canteen") -> Webhook:
    effect = parse_effect({"webhook": {
        "name": name, "url": url, "received_at_param": "received_at",
        "headers": {"Authorization": "Bearer {{secret:CANTEEN_TOKEN}}"},
    }})
    assert isinstance(effect, Webhook)
    return effect


async def _seed_account(session: AsyncSession) -> uuid.UUID:
    account_id = uuid.uuid4()
    await insert_row(
        session, Account, id=account_id, name=f"acct-{account_id}", imap_host="imap.example.com",
        imap_port=993, imap_user="u@example.com", imap_password="pw",
    )
    return account_id


async def _seed_folder(
    session: AsyncSession, account_id: uuid.UUID, special_use: str | None = None,
) -> uuid.UUID:
    folder_id = uuid.uuid4()
    await insert_row(
        session, Folder, id=folder_id, account_id=account_id, imap_name=special_use or "INBOX",
        special_use=special_use,
    )
    return folder_id


async def _seed_message(
    session: AsyncSession, account_id: uuid.UUID, folder_id: uuid.UUID, *,
    subject: str = "Guten Appetit", received_at: datetime = _NOW,
    raw: bytes | None = _RAW,
) -> tuple[uuid.UUID, bytes]:
    message_id, header = uuid.uuid4(), f"<{uuid.uuid4()}@example.com>"
    await insert_row(
        session, Message,
        id=message_id, account_id=account_id, folder_id=folder_id, imap_uid=next(_uid),
        thread_id=uuid.uuid4(), message_id=header, from_addr="kitchen@example.com",
        subject=subject, body_text="Schnitzel", received_at=received_at, size_bytes=512,
        is_seen=False, raw_source=raw,
    )
    msg_key = await session.scalar(select(Message.msg_key).where(Message.id == message_id))
    assert msg_key is not None
    return message_id, msg_key


async def _setup(
    db: DatabaseConnection, *, raw: bytes | None = _RAW,
) -> tuple[uuid.UUID, uuid.UUID, bytes]:
    async with db.session() as session:
        account_id = await _seed_account(session)
        folder_id = await _seed_folder(session, account_id)
        message_id, header = await _seed_message(session, account_id, folder_id, raw=raw)
    return account_id, message_id, header


async def _enqueue(
    db: DatabaseConnection, effect: Webhook, account_id: uuid.UUID, message_id: uuid.UUID,
    header: bytes,
) -> bool:
    async with db.session() as session:
        return await repository.enqueue_delivery(
            session, effect, account_id=account_id, msg_key=header, message_id=message_id,
            origin="live", priority=0,
        )


async def _drain(
    db: DatabaseConnection, secrets: SecretRepository, cfg: WebhooksConfig,
    tokens: ClientTokenCache | None = None,
) -> int:
    """Claim and handle until nothing is due, as the worker loop would."""
    queue = WorkQueue(db, WebhookDelivery.__table__)  # type: ignore[arg-type]
    handled = 0
    while rows := await queue.claim_batch(
        worker_id="t", batch_size=1, lease_seconds=60, max_attempts=cfg.max_attempts,
    ):
        for row in rows:
            await run_claimed(
                queue, row, worker_id="t", lease_seconds=60,
                handle_item=lambda opened_row: handle_delivery(
                    opened_row, "t", queue, db, secrets, cfg, None, None, tokens,
                ),
            )
            handled += 1
    return handled


async def _row(db: DatabaseConnection, account_id: uuid.UUID) -> Any:
    async with db.session() as session:
        return (
            await session.scalars(
                select(WebhookDelivery).where(WebhookDelivery.account_id == account_id)
            )
        ).one()


async def _alerts(db: DatabaseConnection, account_id: uuid.UUID) -> list[Any]:
    async with db.session() as session:
        return list(
            (
                await session.execute(
                    select(Alert.kind, Alert.title, Alert.body)
                    .where(Alert.account_id == account_id)
                )
            ).all()
        )


async def _secrets(db: DatabaseConnection, *, set_token: bool = True) -> SecretRepository:
    repo = SecretRepository(db)
    if set_token:
        await repo.put(OWNER_USER_ID, "CANTEEN_TOKEN", _TOKEN)
    else:
        for stored in await repo.list_all(OWNER_USER_ID):
            await repo.delete(OWNER_USER_ID, stored.id)
    return repo


class _TokenEndpoint:
    """A token endpoint answering every request from one scripted (status, body)."""

    def __init__(self, status: int, body: dict[str, Any]) -> None:
        self.requests: list[dict[str, Any]] = []
        endpoint = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", 0))
                endpoint.requests.append({
                    "headers": dict(self.headers.items()), "form": parse_qs(
                        self.rfile.read(length).decode()),
                })
                payload = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args: object) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}/oauth/v2/token"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _oauth_effect(url: str, name: str = "canteen") -> Webhook:
    effect = parse_effect({"webhook": {
        "name": name, "url": url, "headers": {"Authorization": "Bearer {{oauth:RECEIVER}}"},
    }})
    assert isinstance(effect, Webhook)
    return effect


def _client_document(token_url: str) -> str:
    return json.dumps({
        "token_url": token_url, "client_id": "forwarder", "client_secret": _TOKEN,
        "scope": "openid audience",
    })


async def test_an_oauth_header_carries_a_token_fetched_once_for_several_deliveries(
    migrated_db: DatabaseConnection, stub_factory: Any,
) -> None:
    receiver = stub_factory([201])
    endpoint = _TokenEndpoint(200, {"access_token": "at-live", "expires_in": 3600})
    try:
        secrets = await _secrets(migrated_db)
        await secrets.put(OWNER_USER_ID, "RECEIVER", _client_document(endpoint.url))
        cfg = _cfg()
        tokens = ClientTokenCache(
            request_timeout_seconds=cfg.request_timeout_seconds,
            refresh_margin_seconds=cfg.token_refresh_margin_seconds,
        )
        account_id, first, first_header = await _setup(migrated_db)
        async with migrated_db.session() as session:
            folder_id = await _seed_folder(session, account_id, "archive")
            second, second_header = await _seed_message(
                session, account_id, folder_id, subject="Zweite Mail",
            )
        effect = _oauth_effect(receiver.url)
        await _enqueue(migrated_db, effect, account_id, first, first_header)
        await _enqueue(migrated_db, effect, account_id, second, second_header)

        assert await _drain(migrated_db, secrets, cfg, tokens) == 2

        assert [r["headers"]["Authorization"] for r in receiver.requests] == ["Bearer at-live"] * 2
        assert len(endpoint.requests) == 1
        assert endpoint.requests[0]["form"] == {
            "grant_type": ["client_credentials"], "scope": ["openid audience"],
        }
        assert endpoint.requests[0]["headers"]["Authorization"].startswith("Basic ")
        assert await _alerts(migrated_db, account_id) == []
    finally:
        endpoint.close()


async def test_a_refused_client_fails_the_delivery_with_an_alert_that_names_no_value(
    migrated_db: DatabaseConnection, stub_factory: Any,
) -> None:
    receiver = stub_factory([201])
    endpoint = _TokenEndpoint(401, {"error": "invalid_client", "echo": _TOKEN})
    try:
        secrets = await _secrets(migrated_db)
        await secrets.put(OWNER_USER_ID, "RECEIVER", _client_document(endpoint.url))
        cfg = _cfg()
        tokens = ClientTokenCache(
            request_timeout_seconds=cfg.request_timeout_seconds,
            refresh_margin_seconds=cfg.token_refresh_margin_seconds,
        )
        account_id, message_id, header = await _setup(migrated_db)
        await _enqueue(migrated_db, _oauth_effect(receiver.url), account_id, message_id, header)

        await _drain(migrated_db, secrets, cfg, tokens)

        assert receiver.requests == []
        row = await _row(migrated_db, account_id)
        assert row.status == "failed"
        assert row.last_error == "token request for RECEIVER answered HTTP 401"
        alerts = await _alerts(migrated_db, account_id)
        assert [a.kind for a in alerts] == ["webhook_failed"]
        assert _TOKEN not in alerts[0].title + alerts[0].body
    finally:
        endpoint.close()


async def test_an_oauth_header_without_client_support_fails_instead_of_sending_it_bare(
    migrated_db: DatabaseConnection, stub_factory: Any,
) -> None:
    receiver = stub_factory([201])
    secrets = await _secrets(migrated_db)
    await secrets.put(OWNER_USER_ID, "RECEIVER", _client_document("http://127.0.0.1:9/token"))
    account_id, message_id, header = await _setup(migrated_db)
    await _enqueue(migrated_db, _oauth_effect(receiver.url), account_id, message_id, header)

    await _drain(migrated_db, secrets, _cfg())

    assert receiver.requests == []
    assert (await _row(migrated_db, account_id)).status == "failed"


async def test_success_posts_the_raw_bytes_once_with_the_resolved_header(
    migrated_db: DatabaseConnection, stub_factory: Any,
) -> None:
    stub = stub_factory([201])
    secrets = await _secrets(migrated_db)
    account_id, message_id, header = await _setup(migrated_db)
    effect = _effect(stub.url)

    assert await _enqueue(migrated_db, effect, account_id, message_id, header) is True
    assert await _drain(migrated_db, secrets, _cfg()) == 1

    assert len(stub.requests) == 1
    request = stub.requests[0]
    assert request["body"] == _RAW
    assert request["headers"]["Content-Type"] == "message/rfc822"
    assert request["headers"]["Authorization"] == f"Bearer {_TOKEN}"
    query = parse_qs(urlsplit(request["path"]).query)
    assert query == {"received_at": ["2026-06-01T12:00:00+00:00"]}

    row = await _row(migrated_db, account_id)
    assert (row.status, row.http_status, row.attempts) == ("done", 201, 1)
    assert row.delivered_at is not None

    # Delivered mail is never queued again, nor claimed again.
    assert await _enqueue(migrated_db, effect, account_id, message_id, header) is False
    assert await _drain(migrated_db, secrets, _cfg()) == 0
    assert len(stub.requests) == 1
    assert await _alerts(migrated_db, account_id) == []


async def test_a_5xx_is_retried_and_the_success_is_final(
    migrated_db: DatabaseConnection, stub_factory: Any,
) -> None:
    stub = stub_factory([503, 201])
    secrets = await _secrets(migrated_db)
    account_id, message_id, header = await _setup(migrated_db)
    await _enqueue(migrated_db, _effect(stub.url), account_id, message_id, header)

    await _drain(migrated_db, secrets, _cfg())

    assert len(stub.requests) == 2
    row = await _row(migrated_db, account_id)
    assert (row.status, row.http_status, row.attempts) == ("done", 201, 2)
    assert await _alerts(migrated_db, account_id) == []


async def test_a_4xx_is_not_retried_and_raises_an_alert_then_can_be_requeued(
    migrated_db: DatabaseConnection, stub_factory: Any,
) -> None:
    stub = stub_factory([400, 201])
    secrets = await _secrets(migrated_db)
    account_id, message_id, header = await _setup(migrated_db)
    effect = _effect(stub.url)
    await _enqueue(migrated_db, effect, account_id, message_id, header)

    await _drain(migrated_db, secrets, _cfg())

    assert len(stub.requests) == 1
    row = await _row(migrated_db, account_id)
    assert (row.status, row.http_status, row.last_error) == ("failed", 400, "HTTP 400")
    assert row.error_class == "http_400"
    alerts = await _alerts(migrated_db, account_id)
    assert [a.kind for a in alerts] == ["webhook_failed"]
    assert "HTTP 400" in alerts[0].body and "Guten Appetit" in alerts[0].title
    assert _TOKEN not in alerts[0].title + alerts[0].body

    # A failed row still blocks the rule from queueing the same mail again.
    assert await _enqueue(migrated_db, effect, account_id, message_id, header) is False

    async with migrated_db.session() as session:
        assert await repository.requeue_failed(session, row.id) is True
    await _drain(migrated_db, secrets, _cfg())
    assert len(stub.requests) == 2
    assert (await _row(migrated_db, account_id)).status == "done"


async def test_requeue_only_moves_a_failed_delivery(
    migrated_db: DatabaseConnection, stub_factory: Any,
) -> None:
    stub = stub_factory([201])
    secrets = await _secrets(migrated_db)
    account_id, message_id, header = await _setup(migrated_db)
    await _enqueue(migrated_db, _effect(stub.url), account_id, message_id, header)
    await _drain(migrated_db, secrets, _cfg())
    row = await _row(migrated_db, account_id)

    async with migrated_db.session() as session:
        assert await repository.requeue_failed(session, row.id) is False
    await _drain(migrated_db, secrets, _cfg())
    assert len(stub.requests) == 1


async def test_exhausted_retries_fail_and_alert(
    migrated_db: DatabaseConnection, stub_factory: Any,
) -> None:
    stub = stub_factory([500])
    secrets = await _secrets(migrated_db)
    account_id, message_id, header = await _setup(migrated_db)
    await _enqueue(migrated_db, _effect(stub.url), account_id, message_id, header)

    await _drain(migrated_db, secrets, _cfg(max_attempts=3))

    assert len(stub.requests) == 3
    row = await _row(migrated_db, account_id)
    assert (row.status, row.attempts) == ("failed", 3)
    alerts = await _alerts(migrated_db, account_id)
    assert len(alerts) == 1
    assert "gave up after 3 attempts" in alerts[0].body


async def test_a_refused_connection_is_a_transient_failure(
    migrated_db: DatabaseConnection, stub_factory: Any,
) -> None:
    stub = stub_factory([201])
    url = stub.url
    stub.close()
    secrets = await _secrets(migrated_db)
    account_id, message_id, header = await _setup(migrated_db)
    await _enqueue(migrated_db, _effect(url), account_id, message_id, header)

    await _drain(migrated_db, secrets, _cfg(max_attempts=2))

    row = await _row(migrated_db, account_id)
    assert (row.status, row.attempts) == ("failed", 2)
    assert "ConnectError" in row.last_error
    assert _TOKEN not in row.last_error


async def test_a_missing_secret_makes_no_request_and_names_only_the_secret(
    migrated_db: DatabaseConnection, stub_factory: Any,
) -> None:
    stub = stub_factory([201])
    secrets = await _secrets(migrated_db, set_token=False)
    account_id, message_id, header = await _setup(migrated_db)
    await _enqueue(migrated_db, _effect(stub.url), account_id, message_id, header)

    await _drain(migrated_db, secrets, _cfg())

    assert stub.requests == []
    row = await _row(migrated_db, account_id)
    assert row.status == "failed"
    assert "CANTEEN_TOKEN" in row.last_error
    assert len(await _alerts(migrated_db, account_id)) == 1


async def test_a_message_whose_raw_source_was_never_stored_fails_without_a_request(
    migrated_db: DatabaseConnection, stub_factory: Any,
) -> None:
    stub = stub_factory([201])
    secrets = await _secrets(migrated_db)
    account_id, message_id, header = await _setup(migrated_db, raw=None)
    await _enqueue(migrated_db, _effect(stub.url), account_id, message_id, header)

    await _drain(migrated_db, secrets, _cfg())

    assert stub.requests == []
    assert (await _row(migrated_db, account_id)).status == "failed"
    assert len(await _alerts(migrated_db, account_id)) == 1


async def test_a_mail_expunged_before_its_delivery_is_still_delivered(
    migrated_db: DatabaseConnection, stub_factory: Any,
) -> None:
    stub = stub_factory([201])
    secrets = await _secrets(migrated_db)
    account_id, message_id, header = await _setup(migrated_db)
    await _enqueue(migrated_db, _effect(stub.url), account_id, message_id, header)
    # A rule [webhook, expunge] expunges the mail in the same pass that queued it.
    async with migrated_db.session() as session:
        await session.execute(
            text("UPDATE messages SET expunged_at = now() WHERE id = :id"), {"id": message_id},
        )

    await _drain(migrated_db, secrets, _cfg())

    assert len(stub.requests) == 1
    assert stub.requests[0]["body"] == _RAW
    assert (await _row(migrated_db, account_id)).status == "done"
    assert await _alerts(migrated_db, account_id) == []


async def test_a_mail_gone_from_the_mirror_fails_with_an_alert(
    migrated_db: DatabaseConnection, stub_factory: Any,
) -> None:
    stub = stub_factory([201])
    secrets = await _secrets(migrated_db)
    account_id, message_id, header = await _setup(migrated_db)
    await _enqueue(migrated_db, _effect(stub.url), account_id, message_id, header)
    async with migrated_db.session() as session:
        await session.execute(text("DELETE FROM messages WHERE id = :id"), {"id": message_id})

    await _drain(migrated_db, secrets, _cfg())

    assert stub.requests == []
    assert (await _row(migrated_db, account_id)).status == "failed"
    assert len(await _alerts(migrated_db, account_id)) == 1


async def test_a_response_slower_than_five_seconds_is_one_request_within_the_configured_timeout(
    migrated_db: DatabaseConnection, stub_factory: Any,
) -> None:
    stub = stub_factory([201], delay=6.0)
    secrets = await _secrets(migrated_db)
    account_id, message_id, header = await _setup(migrated_db)
    await _enqueue(migrated_db, _effect(stub.url), account_id, message_id, header)

    await _drain(migrated_db, secrets, _cfg(request_timeout_seconds=30))

    assert len(stub.requests) == 1
    row = await _row(migrated_db, account_id)
    assert (row.status, row.attempts) == ("done", 1)


async def test_a_response_slower_than_the_configured_timeout_is_a_transient_failure(
    migrated_db: DatabaseConnection, stub_factory: Any,
) -> None:
    stub = stub_factory([201], delay=3.0)
    secrets = await _secrets(migrated_db)
    account_id, message_id, header = await _setup(migrated_db)
    await _enqueue(migrated_db, _effect(stub.url), account_id, message_id, header)

    await _drain(migrated_db, secrets, _cfg(max_attempts=1, request_timeout_seconds=1))

    row = await _row(migrated_db, account_id)
    assert row.status == "failed"
    assert "timed out" in row.last_error or "Timeout" in row.last_error


async def test_a_delivery_left_pending_at_its_last_attempt_is_failed_and_alerted(
    migrated_db: DatabaseConnection, stub_factory: Any,
) -> None:
    stub = stub_factory([201])
    secrets = await _secrets(migrated_db)
    account_id, message_id, header = await _setup(migrated_db)
    await _enqueue(migrated_db, _effect(stub.url), account_id, message_id, header)
    # What the lease reaper leaves behind when the worker died on the last attempt.
    async with migrated_db.session() as session:
        await session.execute(
            text("UPDATE webhook_deliveries SET attempts = 3 WHERE account_id = :a"),
            {"a": account_id},
        )

    assert await _drain(migrated_db, secrets, _cfg(max_attempts=3)) == 0
    owner = owner_scope()
    assert (
        await fail_exhausted_deliveries(migrated_db, owner, _cfg(max_attempts=3), None, None)
    ) >= 1

    assert stub.requests == []
    row = await _row(migrated_db, account_id)
    assert row.status == "failed"
    assert "gave up after 3 attempts" in row.last_error
    assert [a.kind for a in await _alerts(migrated_db, account_id)] == ["webhook_failed"]
    # Once failed it is not swept again.
    assert (
        await fail_exhausted_deliveries(migrated_db, owner, _cfg(max_attempts=3), None, None)
    ) == 0
    assert len(await _alerts(migrated_db, account_id)) == 1


async def test_a_retry_uses_the_rules_current_destination(
    migrated_db: DatabaseConnection, stub_factory: Any,
) -> None:
    broken, fixed = stub_factory([400]), stub_factory([201])
    secrets = await _secrets(migrated_db)
    account_id, message_id, header = await _setup(migrated_db)
    await _enqueue(migrated_db, _effect(broken.url), account_id, message_id, header)
    await _drain(migrated_db, secrets, _cfg())
    row = await _row(migrated_db, account_id)
    assert row.status == "failed"

    async with migrated_db.session() as session:
        assert await repository.requeue_failed(session, row.id, effect=_effect(fixed.url)) is True
    await _drain(migrated_db, secrets, _cfg())

    assert len(broken.requests) == 1
    assert len(fixed.requests) == 1
    assert (await _row(migrated_db, account_id)).status == "done"


async def test_retry_all_failed_requeues_every_failed_delivery_of_one_webhook(
    migrated_db: DatabaseConnection, stub_factory: Any,
) -> None:
    broken, fixed = stub_factory([400]), stub_factory([201])
    name = f"canteen-{uuid.uuid4().hex[:8]}"
    secrets = await _secrets(migrated_db)
    account_id, first, first_header = await _setup(migrated_db)
    async with migrated_db.session() as session:
        folder_id = await _seed_folder(session, account_id, special_use="archive")
        second, second_header = await _seed_message(session, account_id, folder_id)
    other = _effect(broken.url, name="other")
    await _enqueue(migrated_db, _effect(broken.url, name=name), account_id, first, first_header)
    await _enqueue(migrated_db, _effect(broken.url, name=name), account_id, second, second_header)
    await _enqueue(migrated_db, other, account_id, first, first_header)
    await _drain(migrated_db, secrets, _cfg())

    async with migrated_db.session() as session:
        count = await repository.requeue_all_failed(
            session, name, account_ids=[account_id], effect=_effect(fixed.url, name=name))
    assert count == 2
    await _drain(migrated_db, secrets, _cfg())

    assert len(fixed.requests) == 2
    async with migrated_db.session() as session:
        rows = await repository.list_deliveries(
            session, account_ids=[account_id], name=None, status=None, limit=500)
    by_name = {
        (r.name, r.status) for r in rows if r.account_id == account_id
    }
    assert by_name == {(name, "done"), ("other", "failed")}


async def test_the_rule_effect_queues_one_delivery_and_a_dry_run_queues_none(
    migrated_db: DatabaseConnection,
) -> None:
    account_id, message_id, _ = await _setup(migrated_db)
    effect = _effect("http://127.0.0.1:9/never")
    async with migrated_db.session() as session:
        view = await load_message_view(session, message_id)
    assert view is not None

    for apply, expected in ((False, 0), (True, 1), (True, 1)):
        _, applied = await apply_effects(
            migrated_db, view, (effect,), apply=apply, folders=None,  # type: ignore[arg-type]
            event_ring=None, stage_id="canteen",
        )
        assert len(applied) == 1
        async with migrated_db.session() as session:
            count = (
                await session.execute(
                    text("SELECT count(*) FROM webhook_deliveries WHERE account_id = :a"),
                    {"a": account_id},
                )
            ).scalar_one()
        assert count == expected
    assert applied[0].applied is False
    assert "already queued" in applied[0].detail


async def test_backfill_queues_matches_oldest_first_and_only_once(
    migrated_db: DatabaseConnection,
) -> None:
    async with migrated_db.session() as session:
        account_id = await _seed_account(session)
        inbox = await _seed_folder(session, account_id)
        junk = await _seed_folder(session, account_id, special_use="junk")
        trash = await _seed_folder(session, account_id, special_use="trash")
        archive = await _seed_folder(session, account_id, special_use="archive")
        # Inserted newest first, so insertion order cannot pass for received order.
        newest, _ = await _seed_message(
            session, account_id, inbox, received_at=_NOW + timedelta(days=2))
        oldest, _ = await _seed_message(session, account_id, inbox, received_at=_NOW)
        middle, _ = await _seed_message(
            session, account_id, inbox, received_at=_NOW + timedelta(days=1))
        await _seed_message(
            session, account_id, inbox, subject="Something else", received_at=_NOW)
        await _seed_message(session, account_id, junk, received_at=_NOW)
        await _seed_message(session, account_id, trash, received_at=_NOW)
        archived, _ = await _seed_message(
            session, account_id, archive, received_at=_NOW + timedelta(days=3))
        await _seed_message(
            session, account_id, inbox, received_at=_NOW - timedelta(days=30))  # before `since`

    stage = StageDefinition(
        stage_id="canteen", type="match", name="canteen",
        config={
            "when": {"subject_contains": "Guten Appetit"},
            "effects": [{"webhook": {
                "name": "canteen", "url": "http://127.0.0.1:9/never",
                "headers": {"Authorization": "Bearer {{secret:CANTEEN_TOKEN}}"},
            }}],
        },
        accounts=(account_id,),
    )
    since = _NOW - timedelta(days=1)

    dry = await backfill_webhook(
        migrated_db, (stage,), "canteen", account_ids=frozenset({account_id}), since=since,
        until=None, limit=100, dry_run=True)
    assert (dry.matched, dry.queued, dry.already_queued) == (4, 4, 0)
    async with migrated_db.session() as session:
        assert not [
            r for r in await repository.list_deliveries(
                session, account_ids=[account_id], name="canteen", status=None, limit=500)
            if r.account_id == account_id
        ]

    first = await backfill_webhook(
        migrated_db, (stage,), "canteen", account_ids=frozenset({account_id}), since=since,
        until=None, limit=100, dry_run=False)
    assert (first.scanned, first.matched, first.queued, first.already_queued) == (7, 4, 4, 0)
    assert first.truncated is False

    async with migrated_db.session() as session:
        rows = [
            r for r in await repository.list_deliveries(
                session, account_ids=[account_id], name="canteen", status="pending", limit=50)
            if r.account_id == account_id
        ]
    by_due = [r.message_id for r in sorted(rows, key=lambda r: r.next_attempt_at)]
    assert by_due == [oldest, middle, newest, archived]
    assert {r.priority for r in rows} == {BACKFILL_PRIORITY}
    assert {r.origin for r in rows} == {"backfill"}

    second = await backfill_webhook(
        migrated_db, (stage,), "canteen", account_ids=frozenset({account_id}), since=since,
        until=None, limit=100, dry_run=False)
    assert (second.matched, second.queued, second.already_queued) == (4, 0, 4)


async def test_a_truncated_backfill_continues_from_its_cursor(
    migrated_db: DatabaseConnection,
) -> None:
    async with migrated_db.session() as session:
        account_id = await _seed_account(session)
        inbox = await _seed_folder(session, account_id)
        ids = [
            (await _seed_message(
                session, account_id, inbox, received_at=_NOW + timedelta(hours=n)))[0]
            for n in range(5)
        ]
        # Same instant as the third: the cursor has to break the tie by id.
        ids.append((await _seed_message(
            session, account_id, inbox, received_at=_NOW + timedelta(hours=2)))[0])
    stage = StageDefinition(
        stage_id="canteen", type="match", name="canteen",
        config={
            "when": {"subject_contains": "Guten Appetit"},
            "effects": [{"webhook": {"name": "canteen", "url": "http://127.0.0.1:9/never"}}],
        },
        accounts=(account_id,),
    )
    since = _NOW - timedelta(days=1)

    seen = 0
    cursor = None
    calls = 0
    while True:
        result = await backfill_webhook(
            migrated_db, (stage,), "canteen", account_ids=frozenset({account_id}),
            since=since, until=None, limit=2, dry_run=False, after=cursor,
        )
        calls += 1
        seen += result.scanned
        assert result.queued == result.scanned
        if not result.truncated:
            assert result.next_cursor is None
            break
        assert result.next_cursor is not None
        cursor = result.next_cursor
        assert calls < 10
    assert (seen, calls) == (6, 3)

    async with migrated_db.session() as session:
        rows = [
            r for r in await repository.list_deliveries(
                session, account_ids=[account_id], name="canteen", status=None, limit=500)
            if r.account_id == account_id
        ]
    assert sorted(r.message_id for r in rows) == sorted(ids)


async def test_backfill_of_an_unknown_webhook_name_is_an_error(
    migrated_db: DatabaseConnection,
) -> None:
    from mail_verdict.webhooks.backfill import WebhookNotConfiguredError

    with pytest.raises(WebhookNotConfiguredError):
        await backfill_webhook(
            migrated_db, (), "nope", account_ids=frozenset(), since=_NOW, until=None, limit=10,
            dry_run=True,
        )


async def test_backfill_never_reaches_mail_beyond_the_given_accounts(
    migrated_db: DatabaseConnection,
) -> None:
    """A rule that names no accounts means all of its owner's, not all of
    them: another user's mail that matches it is not queued."""
    async with migrated_db.session() as session:
        mine, other = await _seed_account(session), await _seed_account(session)
        mine_inbox = await _seed_folder(session, mine)
        other_inbox = await _seed_folder(session, other)
        own_mail, _ = await _seed_message(session, mine, mine_inbox, received_at=_NOW)
        await _seed_message(session, other, other_inbox, received_at=_NOW)
    stage = StageDefinition(
        stage_id="canteen", type="match", name="canteen",
        config={
            "when": {"subject_contains": "Guten Appetit"},
            "effects": [{"webhook": {"name": "canteen", "url": "http://127.0.0.1:9/never"}}],
        },
        accounts=None,
    )

    result = await backfill_webhook(
        migrated_db, (stage,), "canteen", account_ids=frozenset({mine}),
        since=_NOW - timedelta(days=1), until=None, limit=100, dry_run=False,
    )

    assert result.queued == 1
    async with migrated_db.session() as session:
        queued = [
            r for r in await repository.list_deliveries(
                session, account_ids=[mine, other], name="canteen", status=None, limit=500)
            if r.account_id in (mine, other)
        ]
    assert [r.message_id for r in queued] == [own_mail]


async def test_a_delivery_carries_its_own_persons_secret(
    migrated_db: DatabaseConnection, stub_factory: Any,
) -> None:
    """Two people use one webhook name and one secret name; each of their mails
    goes out with their own value, and a value is no plain text in its row."""
    stub = stub_factory([201])
    repo = SecretRepository(migrated_db)
    sent: dict[str, uuid.UUID] = {}
    for _ in range(2):
        person = await insert_user(migrated_db, role="admin")
        act_for(person)
        token = f"tok-{person.hex}"
        await repo.put(person, "CANTEEN_TOKEN", token)
        account_id, message_id, key = await _setup(migrated_db)
        await own_account(migrated_db, account_id, person)
        assert await _enqueue(migrated_db, _effect(stub.url), account_id, message_id, key)
        sent[f"Bearer {token}"] = account_id

    await _drain(migrated_db, repo, _cfg())

    assert {r["headers"]["Authorization"] for r in stub.requests} == set(sent)
    async with migrated_db.session() as session:
        stored = await session.scalar(text("SELECT string_agg(s::text, '') FROM secrets s"))
    assert all(token.removeprefix("Bearer ").encode().hex() not in stored for token in sent)


async def test_a_locked_persons_delivery_waits_and_goes_out_once(
    migrated_db: DatabaseConnection, stub_factory: Any,
) -> None:
    stub = stub_factory([201])
    person = await insert_user(migrated_db, role="admin")
    act_for(person)
    repo = SecretRepository(migrated_db)
    await repo.put(person, "CANTEEN_TOKEN", _TOKEN)
    account_id, message_id, key = await _setup(migrated_db)
    await own_account(migrated_db, account_id, person)
    await _enqueue(migrated_db, _effect(stub.url), account_id, message_id, key)

    TEST_KEYS.lock(person)
    try:
        await _drain(migrated_db, repo, _cfg())
        assert stub.requests == []
    finally:
        TEST_KEYS.unlock(person)
    act_for(person)
    assert (await _row(migrated_db, account_id)).attempts == 0

    await _drain(migrated_db, repo, _cfg())
    await _drain(migrated_db, repo, _cfg())

    assert [r["body"] for r in stub.requests] == [_RAW]


# --- where a person's webhook may go ---------------------------------------------------------
#
# 127.0.0.1 stands for the public internet and 127.0.0.2 for a service only the server reaches:
# a refusal is proven by that service never seeing a request.

_INSIDE = "127.0.0.2"


@pytest.fixture()
def names(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """What names resolve to: each lookup takes the next answer, the last one stays."""
    monkeypatch.setattr(
        endpoint_guard, "is_public_address", lambda address: address == "127.0.0.1",
    )
    known: dict[str, list[str]] = {}
    real = socket.getaddrinfo

    def lookup(host: Any, port: Any, *args: Any, **options: Any) -> Any:
        name = host.decode() if isinstance(host, bytes) else host
        if name in known:
            answers = known[name]
            host = answers.pop(0) if len(answers) > 1 else answers[0]
        return real(host, port, *args, **options)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    return known


async def _send_as(
    db: DatabaseConnection, role: str, url: str, *, secret: str = _TOKEN,
    headers: dict[str, str] | None = None,
) -> Any:
    """One attempt of a new person's webhook to `url`, and the row it leaves."""
    person = await insert_user(db, role=role)
    account_id, message_id, msg_key = await _setup(db)
    await own_account(db, account_id, person)
    repo = SecretRepository(db)
    with keys_of(person):
        await repo.put(person, "CANTEEN_TOKEN", secret)
        effect = parse_effect({"webhook": {
            "name": "canteen", "url": url,
            "headers": headers or {"Authorization": "Bearer {{secret:CANTEEN_TOKEN}}"},
        }})
        assert isinstance(effect, Webhook)
        await _enqueue(db, effect, account_id, message_id, msg_key)
        await _drain(
            db, repo, _cfg(max_attempts=1),
            ClientTokenCache(request_timeout_seconds=5, refresh_margin_seconds=30),
        )
        return await _row(db, account_id)


@pytest.mark.parametrize("by_name", [False, True])
async def test_a_persons_webhook_never_reaches_an_internal_service_and_an_admins_does(
    migrated_db: DatabaseConnection, stub_factory: Any, names: dict[str, list[str]], by_name: bool,
) -> None:
    inside = stub_factory([200], address=_INSIDE)
    names["database.internal"] = [_INSIDE]
    url = inside.url.replace(_INSIDE, "database.internal") if by_name else inside.url

    refused = await _send_as(migrated_db, "user", url)
    assert (refused.status, refused.error_class) == ("failed", "not_public")
    assert inside.requests == []

    assert (await _send_as(migrated_db, "admin", url)).status == "done"
    assert len(inside.requests) == 1


async def test_a_public_receiver_cannot_send_a_persons_webhook_on_to_an_internal_service(
    migrated_db: DatabaseConnection, stub_factory: Any, names: dict[str, list[str]],
) -> None:
    inside = stub_factory([200], address=_INSIDE)
    outside = stub_factory([307], location=inside.url)

    assert (await _send_as(migrated_db, "user", outside.url)).error_class == "http_307"
    assert len(outside.requests) == 1
    assert inside.requests == []


async def test_a_redirect_that_is_followed_is_checked_like_the_first_request(
    stub_factory: Any, names: dict[str, list[str]],
) -> None:
    inside = stub_factory([200], address=_INSIDE)
    outside = stub_factory([307], location=inside.url)

    async with httpx.AsyncClient(
        transport=endpoint_guard.PublicOnlyTransport(), follow_redirects=True,
    ) as client:
        with pytest.raises(endpoint_guard.NoPublicAddress):
            await client.post(outside.url, content=b"mail")
    assert len(outside.requests) == 1
    assert inside.requests == []


async def test_a_name_that_changes_its_mind_is_connected_to_where_it_was_checked(
    migrated_db: DatabaseConnection, stub_factory: Any, names: dict[str, list[str]],
) -> None:
    """The second lookup would answer with the internal address: there must be none."""
    outside = stub_factory([200])
    names["two-faced.example"] = ["127.0.0.1", _INSIDE]

    row = await _send_as(
        migrated_db, "user", outside.url.replace("127.0.0.1", "two-faced.example"),
    )

    assert row.status == "done"
    assert outside.requests[0]["headers"]["Host"].startswith("two-faced.example:")


async def test_the_token_request_of_a_persons_webhook_is_held_to_public_addresses_too(
    migrated_db: DatabaseConnection, stub_factory: Any, names: dict[str, list[str]],
) -> None:
    inside, outside = stub_factory([200], address=_INSIDE), stub_factory([200])
    client = json.dumps({"token_url": inside.url, "client_id": "a", "client_secret": "b"})

    row = await _send_as(
        migrated_db, "user", outside.url, secret=client,
        headers={"Authorization": "Bearer {{oauth:CANTEEN_TOKEN}}"},
    )

    assert (row.status, row.error_class) == ("failed", "no_token")
    assert inside.requests == [] and outside.requests == []


async def test_an_unknown_name_and_an_internal_one_are_refused_in_the_same_words(
    migrated_db: DatabaseConnection, names: dict[str, list[str]],
) -> None:
    names["database.internal"] = [_INSIDE]
    rows = [
        await _send_as(migrated_db, "user", f"http://{host}/in")
        for host in ("database.internal", "nothing-here.invalid")
    ]
    assert rows[0].last_error == rows[1].last_error
    assert rows[0].error_class == rows[1].error_class

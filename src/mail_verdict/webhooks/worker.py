"""
The webhook queue's worker: claims one delivery at a time and makes one
HTTP request for it, so deliveries leave in order, one after another.

A rule's `webhook` effect only inserts a `webhook_deliveries` row
(webhooks/repository.py); nothing in a rule pass ever waits on the network.
This worker owns the request, and the outcome of each response class:

  - 2xx: delivered. Terminal; the row is never claimed again, which is what
    keeps a mail from being sent twice after a success.
  - 5xx, 408, 429, a network error or a timeout: retried with jittered
    backoff until `webhooks.max_attempts`, then failed.
  - any other response (a 4xx, a redirect): failed at once. The receiver has
    said the request itself is wrong; sending it again changes nothing.

Where a request may go depends on whose webhook it is, asked for each attempt.
A person without the admin role reaches public addresses only
(push/endpoint_guard.py), the token request of an `{{oauth:NAME}}` header
included; an administrator's webhook may also go to an address only the server
reaches. No redirect is ever followed.

`webhooks.request_timeout_seconds` bounds every phase of the request and the
whole of it, so a receiver that works for longer than httpx's own default
before answering is waited for rather than retried into duplicates.

Every failure that ends a delivery raises a `webhook_failed` alert, so a
mail that never arrived is visible rather than silent. A failed row stays in
the table and blocks re-enqueueing the same mail; re-queueing is explicit
(api/webhooks.py).

A request that times out, or whose worker dies after the receiver processed
it, is retried and can therefore arrive twice; a receiver with no
de-duplication of its own sees that. Nothing narrows it further without the
receiver's cooperation.

No secret value, rendered header, response body or exception text from the
request path is ever logged or stored: error text is built from the
exception's class and the status code only, since a transport error can
quote the header it rejected. That text is sealed, and `error_class` says the
same as a short code.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, cast

import httpx
from sqlalchemy import select, text, update

from mail_verdict.auth.scope import Scope
from mail_verdict.database.envelope import Envelope
from mail_verdict.database.models import GlacierMessage, Message, WebhookDelivery
from mail_verdict.database.repository import AlertRepository
from mail_verdict.push.endpoint_guard import NoPublicAddress, PublicOnlyTransport
from mail_verdict.queue.backoff import compute_backoff
from mail_verdict.queue.manager import QueueManager
from mail_verdict.queue.worker_loop import default_worker_loop
from mail_verdict.seal.keys import when_locked
from mail_verdict.seal.types import open_stored
from mail_verdict.seal.types import stored as as_stored
from mail_verdict.settings.secret_store import SecretUnavailableError
from mail_verdict.webhooks.oauth import NOT_PUBLIC, ClientTokenCache, ClientTokenError
from mail_verdict.webhooks.repository import QUEUE_NAME
from mail_verdict.webhooks.spec import (
    referenced_oauth_clients,
    referenced_secrets,
    render_headers,
)

if TYPE_CHECKING:
    from sqlalchemy import Table

    from mail_verdict.api.event_ring import EventRing
    from mail_verdict.config.loader import WebhooksConfig
    from mail_verdict.database.connection import DatabaseConnection
    from mail_verdict.push.vapid import VapidKeyRepository
    from mail_verdict.settings.secret_store import SecretRepository

logger = logging.getLogger(__name__)

_RETRYABLE_STATUSES = frozenset({408, 429})
_BODY_CONTENT_TYPE = "message/rfc822"


@dataclass(frozen=True)
class _Source:
    raw: bytes | None
    received_at: datetime | None


@dataclass(frozen=True)
class _Outcome:
    """How one attempt ended. `kind` is done, transient or permanent; `code`
    says why as a short code, for whoever runs the server."""

    kind: str
    detail: str
    code: str
    http_status: int | None = None


def register_webhooks(
    queue_manager: QueueManager,
    db: DatabaseConnection,
    secret_repo: SecretRepository,
    cfg: WebhooksConfig,
    event_ring: EventRing | None,
    vapid_repo: VapidKeyRepository | None,
) -> None:
    """Register the webhooks queue with the shared QueueManager; nothing
    starts until queue_manager.start(). One worker by default (a fresh
    queue's own concurrency), which is what makes deliveries sequential."""

    tokens = ClientTokenCache(
        request_timeout_seconds=cfg.request_timeout_seconds,
        refresh_margin_seconds=cfg.token_refresh_margin_seconds,
    )
    when_locked(lambda _user_id: tokens.forget())

    async def worker_body(worker_id: str, stop_event: asyncio.Event) -> None:
        work_queue = queue_manager.work_queue(QUEUE_NAME)

        async def handle_item(row: Mapping[str, Any]) -> None:
            await handle_delivery(
                row, worker_id, work_queue, db, secret_repo, cfg, event_ring, vapid_repo,
                tokens,
            )

        await default_worker_loop(
            work_queue, worker_id=worker_id, stop_event=stop_event, batch_size=1,
            lease_seconds=cfg.lease_seconds, handle_item=handle_item,
            poll_interval=cfg.poll_interval_seconds, max_attempts=cfg.max_attempts,
        )

    queue_manager.register(
        QUEUE_NAME, cast("Table", WebhookDelivery.__table__), worker_body,
    )


async def handle_delivery(
    row: Mapping[str, Any],
    worker_id: str,
    work_queue: Any,
    db: DatabaseConnection,
    secret_repo: SecretRepository,
    cfg: WebhooksConfig,
    event_ring: EventRing | None,
    vapid_repo: VapidKeyRepository | None,
    tokens: ClientTokenCache | None = None,
) -> None:
    """Make the request for one claimed delivery and leave the row terminal
    or pending-for-retry. `tokens` serves the `{{oauth:NAME}}` headers; a
    delivery that needs one without it fails."""
    item_id: uuid.UUID = row["id"]
    try:
        source = await _load_source(db, row)
        if source is None:
            outcome = _Outcome(
                "permanent", "the message is no longer in the mirror or a glacier", "message_gone",
            )
        else:
            outcome = await _attempt(
                row, source, secret_repo, cfg, tokens,
                public_only=not (await Scope.for_user(db, row["user_id"])).is_admin,
            )
    except Exception as exc:  # noqa: BLE001 -- anything unexpected is retried, then failed
        outcome = _Outcome("transient", f"unexpected {type(exc).__name__}", "internal")
        logger.warning(
            "Webhook delivery attempt crashed",
            extra={"delivery_id": str(item_id), "error": exc},
        )

    if outcome.kind == "done":
        await _mark_done(db, item_id, worker_id, outcome.http_status)
        return
    if outcome.kind == "transient" and row["attempts"] < cfg.max_attempts:
        delay = compute_backoff(
            row["attempts"], base_seconds=cfg.base_delay_seconds, cap_seconds=cfg.max_delay_seconds,
        )
        await work_queue.retry(
            item_id, worker_id=worker_id,
            next_attempt_at=datetime.now(timezone.utc) + timedelta(seconds=delay),
            last_error=outcome.detail, error_class=outcome.code,
        )
        await _record_status(db, item_id, outcome.http_status)
        return

    reason = (
        outcome.detail if outcome.kind == "permanent"
        else f"{outcome.detail} (gave up after {row['attempts']} attempts)"
    )
    if await work_queue.fail(
        item_id, worker_id=worker_id, last_error=reason, error_class=outcome.code,
    ):
        await _record_status(db, item_id, outcome.http_status)
        await _raise_failure_alert(db, row, reason, event_ring, vapid_repo)


async def fail_exhausted_deliveries(
    db: DatabaseConnection, scope: Scope, cfg: WebhooksConfig, event_ring: EventRing | None,
    vapid_repo: VapidKeyRepository | None,
) -> int:
    """
    Fail every pending delivery of one person's that has already used its last
    attempt, and alert for each.

    A worker that dies during the last attempt leaves its row to the lease
    reaper, which returns it to pending with the attempt still counted; the
    claim never takes a row at the cap, so without this it would wait forever
    with nothing said.

    Returns:
        How many deliveries were failed
    """
    reason = f"worker stopped during the last attempt (gave up after {cfg.max_attempts} attempts)"
    async with db.session() as session:
        result = await session.execute(
            update(WebhookDelivery)
            .where(
                WebhookDelivery.user_id == scope.require_user(),
                WebhookDelivery.status == "pending",
                WebhookDelivery.attempts >= cfg.max_attempts,
            )
            .values(status="failed", last_error=reason, error_class="worker_stopped")
            .returning(
                WebhookDelivery.id, WebhookDelivery.name, WebhookDelivery.account_id,
                WebhookDelivery.message_id, WebhookDelivery.msg_key, WebhookDelivery.generation,
            )
            .execution_options(synchronize_session=False)
        )
        failed = [dict(r._mapping) for r in result.all()]
    for row in failed:
        await _raise_failure_alert(db, row, reason, event_ring, vapid_repo)
    return len(failed)


async def _attempt(
    row: Mapping[str, Any], source: _Source, secret_repo: SecretRepository, cfg: WebhooksConfig,
    tokens: ClientTokenCache | None, *, public_only: bool,
) -> _Outcome:
    def way() -> PublicOnlyTransport | None:
        return PublicOnlyTransport() if public_only else None

    config: Mapping[str, Any] = row["config"]
    if source.raw is None:
        return _Outcome(
            "permanent", "the raw message was not stored (it exceeded the mirror's size limit)",
            "message_too_large",
        )
    if len(source.raw) > cfg.max_body_bytes:
        return _Outcome(
            "permanent", f"message is {len(source.raw)} bytes, over the {cfg.max_body_bytes} limit",
            "message_too_large",
        )

    templates: Mapping[str, str] = config.get("headers") or {}
    clients = referenced_oauth_clients(templates)
    try:
        stored = await secret_repo.resolve_many(
            row["user_id"], [*referenced_secrets(templates), *clients],
        )
    except SecretUnavailableError as exc:
        return _Outcome("permanent", str(exc), "secret_unavailable")
    access_tokens: dict[str, str] = {}
    if clients:
        if tokens is None:
            return _Outcome("permanent", "no OAuth2 client support is configured", "no_token")
        for oauth_client in clients:
            try:
                access_tokens[oauth_client] = await tokens.token(
                    row["user_id"], oauth_client, stored[oauth_client], way(),
                )
            except ClientTokenError as exc:
                return _Outcome(
                    "permanent" if exc.permanent else "transient", exc.detail, "no_token",
                )
    headers = render_headers(templates, stored, access_tokens)
    if any(not _is_header_safe(v) for v in headers.values()):
        return _Outcome(
            "permanent", "a header value, after substituting secrets, is not valid", "bad_header",
        )
    headers["Content-Type"] = _BODY_CONTENT_TYPE

    url = httpx.URL(config["url"])
    param = config.get("received_at_param")
    if param and source.received_at is not None:
        url = url.copy_add_param(param, source.received_at.astimezone(timezone.utc).isoformat())

    try:
        timeout = httpx.Timeout(cfg.request_timeout_seconds)
        async with httpx.AsyncClient(
            follow_redirects=False, timeout=timeout, transport=way(),
        ) as client:
            response = await asyncio.wait_for(
                client.request(config["method"], url, headers=headers, content=source.raw),
                timeout=cfg.request_timeout_seconds,
            )
    except asyncio.TimeoutError:
        return _Outcome("transient", "request timed out", "timed_out")
    except NoPublicAddress:
        return _Outcome("transient", NOT_PUBLIC, "not_public")
    except httpx.HTTPError as exc:
        return _Outcome("transient", f"request failed: {type(exc).__name__}", "no_answer")

    status = response.status_code
    if 200 <= status < 300:
        kind = "done"
    elif status >= 500 or status in _RETRYABLE_STATUSES:
        kind = "transient"
    else:
        kind = "permanent"
    return _Outcome(kind, f"HTTP {status}", f"http_{status}", status)


def _is_header_safe(value: str) -> bool:
    return value.isascii() and value.isprintable()


async def _load_source(db: DatabaseConnection, row: Mapping[str, Any]) -> _Source | None:
    """The message's raw source from the mirror, or from the glacier when it
    has moved there since the rule fired. None when it is in neither.

    An expunged row is still read: a rule that sends and expunges in one pass
    has expunged the mail before its delivery runs, and the row keeps its
    source until PostIMAP removes it."""
    found = None
    async with db.session() as session:
        for model in (Message, GlacierMessage):
            found = (await session.execute(
                select(as_stored(model.raw_source).label("raw_source"), model.received_at)
                .where(model.account_id == row["account_id"], model.msg_key == row["msg_key"])
                .order_by((model.id == row["message_id"]).desc(), model.received_at.desc())
                .limit(1)
            )).one_or_none()
            if found is not None:
                break
    if found is None:
        return None
    # A whole message with its attachments: opened off the event loop.
    raw = await asyncio.to_thread(open_stored, Message.raw_source, found.raw_source)
    return _Source(raw, found.received_at)


async def _subject_of(db: DatabaseConnection, row: Mapping[str, Any]) -> str:
    """The subject a failed delivery is told with."""
    async with db.session() as session:
        for model in (Message, GlacierMessage):
            envelope = await session.scalar(
                select(model.envelope)
                .where(model.account_id == row["account_id"], model.msg_key == row["msg_key"])
                .limit(1)
            )
            if envelope is not None:
                return Envelope.of(envelope).subject or "(no subject)"
    return "(no subject)"


async def _mark_done(
    db: DatabaseConnection, item_id: uuid.UUID, worker_id: str, http_status: int | None,
) -> None:
    """Terminal success in one statement, so the delivered time and status
    can never disagree with the row's state."""
    async with db.session() as session:
        await session.execute(
            text(
                """
                UPDATE webhook_deliveries
                SET status = 'done', http_status = :s, delivered_at = now(), last_error = NULL,
                    error_class = NULL, claimed_by = NULL, claimed_at = NULL,
                    lease_expires_at = NULL
                WHERE id = :id AND status = 'claimed' AND claimed_by = :worker_id
                """
            ),
            {"id": item_id, "worker_id": worker_id, "s": http_status},
        )


async def _record_status(
    db: DatabaseConnection, item_id: uuid.UUID, http_status: int | None,
) -> None:
    async with db.session() as session:
        await session.execute(
            text("UPDATE webhook_deliveries SET http_status = :s WHERE id = :id"),
            {"id": item_id, "s": http_status},
        )


async def _raise_failure_alert(
    db: DatabaseConnection, row: Mapping[str, Any], reason: str,
    event_ring: EventRing | None, vapid_repo: VapidKeyRepository | None,
) -> None:
    from mail_verdict.alerts.dispatch import deliver_alert

    name = row["name"]
    alert = await AlertRepository(db).create_webhook_failed_alert(
        account_id=row["account_id"], message_id=row["message_id"],
        dedupe_key=f"webhook-failed:{row['id']}:{row['generation']}",
        title=f"Webhook {name!r} could not deliver {await _subject_of(db, row)}",
        body=reason,
    )
    logger.warning(
        "Webhook delivery failed",
        extra={"delivery_id": str(row["id"])},
    )
    if alert is not None:
        await deliver_alert(db, event_ring, vapid_repo, alert)

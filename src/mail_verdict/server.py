"""
MailVerdict ASGI Server.

Single app serving:
- /api/* — REST API (FastAPI routers)
- /api/events — SSE real-time updates
- /api/health — readiness check
- /mcp — MCP streamable-http endpoint (FastMCP)

Everything under /api and /mcp but readiness and sign-in discovery requires a
valid bearer token (auth/middleware.py).

Liveness is not one of these routes. It is answered by a plain socket server
on its own port and its own thread (see `start_liveness_server` below),
because an async endpoint here shares the event loop with every other
handler -- a handler that blocks that loop blocks liveness along with it,
which is exactly the failure a liveness probe exists to catch.

PostIMAP handles all IMAP sync. MailVerdict is a pure PostgreSQL application.
The FastAPI root is built first, MCP is mounted underneath it (inverted from
a design where routes get inserted into the MCP app), and one lifespan
composes every component: database, settings, the postimap event listener,
and the spam/rules consumers that listener drives.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any, NamedTuple

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, RedirectResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp

from mail_verdict import __version__
from mail_verdict.api.security_headers import (
    OriginCheckMiddleware,
    SecurityHeadersMiddleware,
    build_content_security_policy,
    compute_inline_script_hashes,
)
from mail_verdict.config import MCP_TRANSPORT, get_config
from mail_verdict.database import close_database, get_db_connection, init_database
from mail_verdict.postimap.commands import request_sync_now
from mail_verdict.postimap.contract import (
    ContractMismatchError,
    assert_contract_version,
    read_postimap_info,
)
from mail_verdict.postimap.listener import PostimapListener, parse_dsn_from_sqlalchemy_url
from mail_verdict.settings.credentials import (
    init_provider_credential_repo,
    reset_provider_credential_repo,
)
from mail_verdict.settings.secret_store import reset_secret_repo
from mail_verdict.settings.service import init_settings_service, reset_settings_service

logger = logging.getLogger(__name__)

_postimap_listener: PostimapListener | None = None
_spam_processor: Any | None = None
_calendar_intake_handler: Any | None = None
_queue_manager: Any | None = None
_embedding_components: Any | None = None
_pipeline_notifier: Any | None = None
_pipeline_reconciler: Any | None = None
_pending_send_timer: Any | None = None
_stalled_outbox_timer: Any | None = None
_provider_alert_timer: Any | None = None
_ownerless_alert_timer: Any | None = None
_reminder_producer: Any | None = None
_reminder_delivery_timer: Any | None = None
_usage_exporter: Any | None = None
_action_submission_pruner: Any | None = None
_mail_alert_finalizer: Any | None = None
_retention_sweeper: Any | None = None
_order_auto_closer: Any | None = None
_order_file_pruner: Any | None = None
_glacier_sweeper: Any | None = None
_read_state_reconciler: Any | None = None
_correspondent_harvester: Any | None = None
_assistant_runner: Any | None = None
_assistant_setup_timers: list[Any] = []
_contract_ok: bool = False
_liveness_server: ThreadingHTTPServer | None = None
_liveness_thread: Thread | None = None


class _LivenessRequestHandler(BaseHTTPRequestHandler):
    """Answers every request 200, from a thread with its own listening
    socket -- there is nothing here for a blocked event loop to hold up."""

    def do_GET(self) -> None:
        body = b'{"status": "alive"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, log_format: str, *args: Any) -> None:
        """Silence the default per-request stderr log -- a probe hits this
        every few seconds for the life of the pod."""


def start_liveness_server(host: str, port: int) -> tuple[ThreadingHTTPServer, Thread]:
    """
    Start the liveness listener: its own socket, its own thread, no asyncio.

    A `ThreadingHTTPServer` so one slow or stuck client can never make the
    next probe queue behind it. Called from `lifespan` below, deliberately
    as its very first action, so liveness is already answering before
    anything that could be slow -- the database connection among it -- has
    even been attempted.

    Args:
        host: Bind address, `config.server.host`.
        port: TCP port to listen on, `config.server.liveness_port`.

    Returns:
        The server and the daemon thread running its `serve_forever()`.
    """
    server = ThreadingHTTPServer((host, port), _LivenessRequestHandler)
    thread = Thread(target=server.serve_forever, daemon=True, name="liveness-server")
    thread.start()
    return server, thread


def stop_liveness_server(server: ThreadingHTTPServer, thread: Thread) -> None:
    """Stop the liveness listener started by `start_liveness_server`."""
    server.shutdown()
    server.server_close()
    thread.join(timeout=1.0)


def get_spam_processor() -> Any | None:
    """Get the global spam feedback listener (for the feedback endpoint)."""
    return _spam_processor


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Lifespan context manager -- initializes all components via DI."""
    global _postimap_listener, _spam_processor, _contract_ok
    global _queue_manager, _pipeline_notifier, _pipeline_reconciler
    global _embedding_components, _calendar_intake_handler
    global _liveness_server, _liveness_thread, _pending_send_timer
    global _mail_alert_finalizer, _retention_sweeper, _read_state_reconciler, _glacier_sweeper
    global _correspondent_harvester
    global _order_auto_closer
    global _order_file_pruner
    global _stalled_outbox_timer, _action_submission_pruner, _provider_alert_timer
    global _ownerless_alert_timer, _reminder_producer, _reminder_delivery_timer
    global _usage_exporter
    global _assistant_runner, _assistant_setup_timers

    config = get_config()

    from mail_verdict.core.logging import setup_logging

    setup_logging(config.server.log_level)
    logger.info("MailVerdict server starting")

    # Started first and stopped last, deliberately outside everything else
    # in this function -- liveness must answer for as long as the process
    # is up, including while the rest of startup (the database connection
    # among it) is still in progress or has failed outright.
    _liveness_server, _liveness_thread = start_liveness_server(
        config.server.host, config.server.liveness_port
    )
    logger.info("Liveness listener started on port %d", config.server.liveness_port)

    await init_database(config.database)
    logger.info("Database initialized")

    db = get_db_connection()

    from mail_verdict.auth.bootstrap import ensure_owner

    await ensure_owner(db, config.auth.owner_subjects)
    settings_service = await init_settings_service(db)
    logger.info("Settings loaded from DB")

    cred_repo = init_provider_credential_repo(db, config.security.encryption_key)
    logger.info(
        "Provider credential storage ready"
        if config.security.encryption_key
        else "No ENCRYPTION_KEY set -- provider keys must come from environment variables",
    )

    from mail_verdict.settings.secret_store import init_secret_repo

    secret_repo = init_secret_repo(db, config.security.encryption_key)

    from mail_verdict.push.vapid import init_vapid_key_repo

    vapid_repo = init_vapid_key_repo(db, config.security.encryption_key)
    logger.info(
        "VAPID key storage ready -- push notifications available"
        if config.security.encryption_key
        else "No ENCRYPTION_KEY set -- push notifications unavailable",
    )

    from mail_verdict.push.relay import init_relay_client

    relay_client = init_relay_client(config.security.encryption_key, config.push)
    native_push_off = relay_client.unavailable_reason()
    if native_push_off:
        logger.info("Native push unavailable: %s", native_push_off)
    else:
        logger.info("Native push available through %s", ", ".join(relay_client.relay_urls))

    from mail_verdict.api.event_ring import EventRing
    from mail_verdict.api.events import init_event_ring

    event_ring = EventRing()
    init_event_ring(event_ring)
    logger.info("EventRing initialized")

    # The feedback listener is always constructed -- it is not gated on a
    # setting at startup, since the pipeline itself (and its classify
    # stage's own account_spam_enabled check) is what decides whether
    # anything gets classified; the listener only ever reacts to a folder
    # move, and a move can happen whether or not spam detection is on.
    from mail_verdict.alerts.dispatch import create_mail_alert_for_arrival
    from mail_verdict.database.repository import (
        AccountPrefsRepository,
        FolderRepository,
        VerdictRepository,
    )
    from mail_verdict.embeddings.worker import register_embeddings
    from mail_verdict.orders.intake import enqueue_thread_follow_up
    from mail_verdict.pipeline.enqueue import (
        build_reconciliation_timer,
        enqueue_live_arrival,
        record_folder_watermark,
    )
    from mail_verdict.pipeline.runner import PipelineRunner
    from mail_verdict.providers import apply_folder_defaults_for_event
    from mail_verdict.queue.manager import init_queue_manager
    from mail_verdict.queue.notify import WorkQueueNotifier
    from mail_verdict.spam.feedback import SpamFeedbackHandler
    from mail_verdict.spam.processor import SpamFeedbackListener

    verdict_repo = VerdictRepository(db)
    folder_repo = FolderRepository(db)
    account_prefs_repo = AccountPrefsRepository(db)
    feedback = SpamFeedbackHandler(db, verdict_repo, event_ring)
    _spam_processor = SpamFeedbackListener(feedback=feedback, folder_repo=folder_repo)
    logger.info("Spam feedback listener initialized")

    # Constructed unconditionally too, the same reasoning as the spam
    # feedback listener -- calendar/intake.py's own message/insert gate
    # is what decides whether anything gets imported, not a setting here.
    from mail_verdict.calendar.intake import CalendarIntakeHandler
    from mail_verdict.calendar.repository import (
        CalendarIntakeRepository,
        CalendarPrefsRepository,
        CollectionRepository,
        DavAccountRepository,
        DavObjectRepository,
    )

    _calendar_intake_handler = CalendarIntakeHandler(
        db, CalendarIntakeRepository(db), DavObjectRepository(db),
        CalendarPrefsRepository(db), CollectionRepository(db), DavAccountRepository(db),
    )
    logger.info("Calendar intake handler initialized")

    dsn = parse_dsn_from_sqlalchemy_url(config.database.url)
    _pipeline_notifier = WorkQueueNotifier(dsn)
    await _pipeline_notifier.start()

    _queue_manager = init_queue_manager(
        db, reserved_for_requests=config.database.reserved_for_requests,
    )
    pipeline_runner = PipelineRunner(
        db, settings_service, cred_repo, account_prefs_repo, event_ring, _pipeline_notifier,
    )
    pipeline_runner.register(_queue_manager)

    # Registered before the manager starts, so its worker supervisor comes up
    # with the rest. Embedding is upstream of the pipeline: a message is
    # encoded first and only then becomes eligible for a run, so both queues
    # have to be running for anything to move.
    _embedding_components = register_embeddings(
        _queue_manager, db, cred_repo, settings_service,
    )

    from mail_verdict.orders.worker import register_orders

    register_orders(_queue_manager, db, cred_repo, settings_service, event_ring)

    from mail_verdict.webhooks.worker import register_webhooks

    register_webhooks(
        _queue_manager, db, secret_repo, config.webhooks, event_ring, vapid_repo,
    )

    await _queue_manager.start()
    await _embedding_components.start()
    logger.info("Pipeline and embedding queues registered and started")

    _pipeline_reconciler = build_reconciliation_timer(db, settings_service)
    await _pipeline_reconciler.start()

    from mail_verdict.outbox.pending import build_pending_send_timer

    _pending_send_timer = build_pending_send_timer(db)
    await _pending_send_timer.start()

    from mail_verdict.alerts.dispatch import build_mail_alert_finalizer_timer

    _mail_alert_finalizer = build_mail_alert_finalizer_timer(
        db, event_ring, vapid_repo, settings_service,
    )
    await _mail_alert_finalizer.start()

    from mail_verdict.outbox.stalled import build_stalled_outbox_timer

    _stalled_outbox_timer = build_stalled_outbox_timer(
        db, event_ring, vapid_repo,
        timedelta(seconds=config.outbox.stalled_alert_after_seconds),
    )
    await _stalled_outbox_timer.start()

    from mail_verdict.alerts.provider_health import build_provider_alert_timer

    _provider_alert_timer = build_provider_alert_timer(
        db, event_ring, vapid_repo,
        timedelta(seconds=config.providers.suspended_alert_after_seconds),
    )
    await _provider_alert_timer.start()

    from mail_verdict.alerts.ownerless import build_ownerless_alert_timer

    _ownerless_alert_timer = build_ownerless_alert_timer(db, event_ring, vapid_repo)
    await _ownerless_alert_timer.start()

    from mail_verdict.alerts.calendar_reminders import (
        ReminderProducer,
        build_reminder_delivery_timer,
        init_reminder_producer,
    )

    _reminder_producer = ReminderProducer(
        db, event_ring,
        sweep_interval_seconds=config.alerts.reminder_sweep_interval_seconds,
        lead_days=config.alerts.reminder_lead_days,
    )
    init_reminder_producer(_reminder_producer)
    await _reminder_producer.start()
    _reminder_delivery_timer = build_reminder_delivery_timer(
        db, event_ring, vapid_repo, config.alerts.reminder_delivery_interval_seconds,
    )
    await _reminder_delivery_timer.start()

    from mail_verdict.alerts.encryption_key import check_encryption_key_once

    try:
        await check_encryption_key_once(
            db, event_ring, vapid_repo, encryption_key=config.security.encryption_key,
        )
    except Exception:
        logger.exception("Could not check for a missing encryption key")

    from mail_verdict.usage.export import build_usage_export_timer

    _usage_exporter = build_usage_export_timer(db, cred_repo, config.usage_export)
    await _usage_exporter.start()

    from mail_verdict.mail_actions.submissions import build_submission_prune_timer

    _action_submission_pruner = build_submission_prune_timer(
        db, timedelta(hours=config.mail_actions.submission_retention_hours),
    )
    await _action_submission_pruner.start()

    from mail_verdict.retention.sweep import build_retention_timer

    _retention_sweeper = build_retention_timer(db)
    await _retention_sweeper.start()

    from mail_verdict.orders.auto_close import build_auto_close_timer

    _order_auto_closer = build_auto_close_timer(db, settings_service, event_ring)
    await _order_auto_closer.start()

    from mail_verdict.orders.file_prune import build_file_prune_timer

    _order_file_pruner = build_file_prune_timer(db, config.order_files.failed_retention_days)
    await _order_file_pruner.start()

    from mail_verdict.glacier.sweep import build_glacier_sweep_timer

    _glacier_sweeper = build_glacier_sweep_timer(db, event_ring, config.glacier, vapid_repo)
    await _glacier_sweeper.start()

    from mail_verdict.alerts.resolve import resolve_for_message_event
    from mail_verdict.filing.read_state import build_read_state_timer, mark_read_on_landing
    from mail_verdict.outbox.stalled import resolve_stalled_for_outbox_event

    _read_state_reconciler = build_read_state_timer(db, event_ring, settings_service)
    await _read_state_reconciler.start()

    from mail_verdict.correspondents.index import build_harvest_timer

    _correspondent_harvester = build_harvest_timer(db)
    await _correspondent_harvester.start()

    from mail_verdict.assistant.runner import AssistantRunner, StoreChatWriter, init_runner
    from mail_verdict.assistant.setup import chat as setup_chat
    from mail_verdict.assistant.setup.timers import create_timers as create_setup_timers

    _assistant_runner = AssistantRunner(db, config.assistant)
    init_runner(_assistant_runner)
    setup_chat.connect(StoreChatWriter(db))
    await _assistant_runner.start()
    _assistant_setup_timers = create_setup_timers(db)
    for timer in _assistant_setup_timers:
        await timer.start()

    async def _on_postimap_event(event: Any) -> None:
        """Dispatch a parsed postimap_events payload to EventRing, the
        pipeline's live-arrival enqueue, the spam feedback listener, and
        the read-state reactions (filing/read_state.py, alerts/resolve.py)."""
        import uuid as _uuid

        try:
            account_uuid = _uuid.UUID(event.account_id)
        except ValueError:
            return

        if event.type == "message":
            sse_data = {
                "id": event.id, "account_id": event.account_id, "folder_id": event.folder_id,
            }
            if event.op == "insert":
                await event_ring.add(account_uuid, "mail.new", sse_data)
                if event.origin == "sync":
                    # Ahead of the alert below: mail landing in Archive or
                    # Trash is read by the time its alert is created, so
                    # that alert resolves at birth instead of announcing.
                    await mark_read_on_landing(db, settings_service, event)
                    await enqueue_live_arrival(db, event, settings_service)
                    await enqueue_thread_follow_up(db, event)
                    if _calendar_intake_handler:
                        await _calendar_intake_handler.handle_message_event(event)
                    try:
                        message_uuid = _uuid.UUID(event.id)
                    except ValueError:
                        message_uuid = None
                    if message_uuid is not None:
                        try:
                            folder_uuid = _uuid.UUID(event.folder_id) if event.folder_id else None
                        except ValueError:
                            folder_uuid = None
                        await create_mail_alert_for_arrival(
                            db, event_ring, vapid_repo,
                            account_id=account_uuid, message_id=message_uuid,
                            settings_service=settings_service,
                            folder_id=folder_uuid,
                        )
                # A row can arrive already read -- the destination half of
                # a move another client made after reading it.
                await resolve_for_message_event(db, event_ring, event.id)
            elif event.op == "update":
                updated: dict[str, Any] = {**sse_data, "changed": list(event.changed)}
                if event.old_folder_id:
                    # A move names both ends, so a client re-reads only the
                    # lists showing either folder.
                    updated["old_folder_id"] = event.old_folder_id
                await event_ring.add(account_uuid, "mail.updated", updated)
                if "folder_id" in event.changed:
                    await mark_read_on_landing(db, settings_service, event)
                if "is_seen" in event.changed:
                    await resolve_for_message_event(db, event_ring, event.id)
                if _spam_processor:
                    await _spam_processor.handle_message_event(event)
            elif event.op == "delete":
                await event_ring.add(account_uuid, "mail.deleted", sse_data)

        elif event.type == "folder":
            if event.op == "insert" or (event.op == "sync_complete" and event.backfill):
                await apply_folder_defaults_for_event(db, event)
            if event.op == "sync_complete":
                await event_ring.add(
                    account_uuid, "folder.synced",
                    {"folder_id": event.folder_id, "backfill": event.backfill},
                )
                await record_folder_watermark(db, event)
            else:
                await event_ring.add(account_uuid, "folder.changed", {"folder_id": event.folder_id})

        elif event.type == "account":
            await event_ring.add(account_uuid, "account.changed", {"id": event.id, "op": event.op})

        elif event.type == "outbox":
            outbox_data = await _outbox_event_payload(db, event)
            await event_ring.add(account_uuid, "outbox.updated", outbox_data)
            if outbox_data.get("status") == "sent":
                await resolve_stalled_for_outbox_event(db, event_ring, event.id)
                # The copy PostIMAP appended to Sent (or Drafts) reaches the
                # mirror only on that folder's next sync, a periodic cycle
                # away for anything but the inbox. Asking for one now lands
                # it -- and the open conversation's refresh with it -- in
                # seconds.
                await request_sync_now(db, account_uuid)

        elif event.type == "notification":
            await event_ring.add(
                account_uuid, "notification.new",
                {"id": event.id, "account_id": event.account_id},
            )

        elif event.type == "dav_account":
            await event_ring.add(
                account_uuid, "calendar.account", {"dav_account_id": event.account_id},
            )
            await _note_reminder_change(account_uuid)

        elif event.type == "dav_collection":
            kind = await _dav_collection_kind(db, event.id)
            sse_type = "contact.collection" if kind == "addressbook" else "calendar.collection"
            payload: dict[str, Any] = {"dav_account_id": event.account_id}
            payload["addressbook_id" if kind == "addressbook" else "calendar_id"] = event.id
            await event_ring.add(account_uuid, sse_type, payload)
            if kind != "addressbook":
                await _note_reminder_change(account_uuid)

        elif event.type == "dav_object":
            context = await _dav_object_event_context(db, event)
            sse_type = "contact.object" if context.kind == "addressbook" else "calendar.object"
            payload = {"id": event.id, "dav_account_id": event.account_id, "op": event.op}
            collection_key = "addressbook_id" if context.kind == "addressbook" else "calendar_id"
            payload[collection_key] = event.collection_id
            if sse_type == "calendar.object":
                payload["dtstart"] = context.dtstart.isoformat() if context.dtstart else None
                payload["dtend"] = context.dtend.isoformat() if context.dtend else None
                payload["is_recurring"] = context.is_recurring
            await event_ring.add(account_uuid, sse_type, payload)
            if context.kind != "addressbook":
                await _note_reminder_change(account_uuid, event.id)
            if event.op == "delete" or ("deleted_at" in event.changed and context.removed):
                _spawn_background(_mark_deleted_dav_chips(db, account_uuid, context.kind, event.id))

        elif event.type == "dav_notification":
            await event_ring.add(
                account_uuid, "notification.new",
                {
                    "id": event.id, "account_id": event.account_id,
                    "dav_account_id": event.account_id,
                },
            )

    async def _note_reminder_change(
        dav_account_id: uuid.UUID, object_id: str | None = None,
    ) -> None:
        """An event, calendar or account changed on the DAV side: its
        owner's reminder alerts follow (alerts/calendar_reminders.py)."""
        if _reminder_producer is None:
            return
        try:
            changed = uuid.UUID(object_id) if object_id else None
        except ValueError:
            changed = None
        try:
            await _reminder_producer.note_dav_account(dav_account_id, changed)
        except Exception:
            logger.exception("Could not note a calendar change for reminders")

    async def _on_postimap_reconnect() -> None:
        from mail_verdict.api.events import broadcast_resync

        await broadcast_resync(db, event_ring)
        if _reminder_producer is not None:
            _reminder_producer.request_sweep()

    _postimap_listener = PostimapListener(dsn)
    _postimap_listener.add_handler(_on_postimap_event)
    _postimap_listener.add_reconnect_handler(_on_postimap_reconnect)
    await _postimap_listener.start()
    logger.info("PostIMAP event listener started")

    _contract_ok = await _check_contract(db)

    yield

    logger.info("MailVerdict server shutting down")

    if _postimap_listener:
        await _postimap_listener.stop()
    if _pipeline_reconciler:
        await _pipeline_reconciler.stop()
    if _pending_send_timer:
        await _pending_send_timer.stop()
    if _mail_alert_finalizer:
        await _mail_alert_finalizer.stop()
    if _stalled_outbox_timer:
        await _stalled_outbox_timer.stop()
    if _provider_alert_timer:
        await _provider_alert_timer.stop()
    if _ownerless_alert_timer:
        await _ownerless_alert_timer.stop()
    if _reminder_producer:
        from mail_verdict.alerts.calendar_reminders import reset_reminder_producer

        await _reminder_producer.stop()
        reset_reminder_producer()
    if _reminder_delivery_timer:
        await _reminder_delivery_timer.stop()
    if _usage_exporter:
        await _usage_exporter.stop()
    if _action_submission_pruner:
        await _action_submission_pruner.stop()
    if _retention_sweeper:
        await _retention_sweeper.stop()
    if _glacier_sweeper:
        await _glacier_sweeper.stop()
    if _order_auto_closer:
        await _order_auto_closer.stop()
    if _order_file_pruner:
        await _order_file_pruner.stop()
    if _read_state_reconciler:
        await _read_state_reconciler.stop()
    if _correspondent_harvester:
        await _correspondent_harvester.stop()
    for timer in _assistant_setup_timers:
        await timer.stop()
    _assistant_setup_timers = []
    if _assistant_runner:
        from mail_verdict.assistant.runner import reset_runner

        await _assistant_runner.stop()
        reset_runner()
    if _embedding_components:
        await _embedding_components.stop()
    if _queue_manager:
        await _queue_manager.stop()
    from mail_verdict.orders.documents import close_extraction_pool

    close_extraction_pool()
    if _pipeline_notifier:
        await _pipeline_notifier.stop()

    _spam_processor = None
    _queue_manager = None
    _embedding_components = None
    _pipeline_notifier = None
    _pipeline_reconciler = None
    _pending_send_timer = None
    _stalled_outbox_timer = None
    _provider_alert_timer = None
    _ownerless_alert_timer = None
    _reminder_producer = None
    _reminder_delivery_timer = None
    _usage_exporter = None
    _action_submission_pruner = None
    _mail_alert_finalizer = None
    _retention_sweeper = None
    _glacier_sweeper = None
    _order_auto_closer = None
    _order_file_pruner = None
    _read_state_reconciler = None
    _correspondent_harvester = None
    _assistant_runner = None
    _contract_ok = False

    from mail_verdict.core.anthropic_provider import reset_anthropic_provider
    from mail_verdict.core.openai_provider import reset_openai_provider
    from mail_verdict.push.relay import reset_relay_client
    from mail_verdict.push.vapid import reset_vapid_key_repo

    reset_anthropic_provider()
    reset_openai_provider()
    reset_provider_credential_repo()
    reset_secret_repo()
    reset_vapid_key_repo()
    reset_relay_client()
    reset_settings_service()
    await close_database()
    logger.info("Database connection closed")

    _postimap_listener = None

    # Stopped last -- liveness should keep answering through every step
    # above, including one that hangs or raises.
    if _liveness_server and _liveness_thread:
        stop_liveness_server(_liveness_server, _liveness_thread)
    _liveness_server = None
    _liveness_thread = None


async def _check_contract(db: Any) -> bool:
    """
    Assert PostIMAP's contract_version at startup.

    A version mismatch is fatal (raises); a missing postimap_info row
    (PostIMAP hasn't finished its own migrations yet) is not fatal here --
    readiness just stays false until it appears, retried by the probe.

    Args:
        db: The initialized DatabaseConnection

    Returns:
        True if the contract version matches
    """
    try:
        async with db.session() as session:
            info = await read_postimap_info(session)
    except Exception:
        logger.warning("Could not read postimap_info yet", exc_info=True)
        return False

    if info is None:
        logger.warning("postimap_info has no row yet -- PostIMAP has not migrated")
        return False

    try:
        assert_contract_version(info)
    except ContractMismatchError:
        logger.exception("PostIMAP contract version mismatch")
        raise

    logger.info(
        "PostIMAP contract version confirmed",
        extra={"contract_version": info.contract_version, "service_version": info.service_version},
    )
    return True


async def _outbox_event_payload(db: Any, event: Any) -> dict[str, Any]:
    """
    Build the outbox.updated SSE payload, re-reading the row's current status/kind.

    The raw NOTIFY only names which columns changed, never their new values
    -- the UI's send/fail/dead toasts and the Sent-folder refresh all key
    off the current status, so it's re-read here rather than forwarded raw.

    itip="reply" marks a row calendar_events.py's respond_to_event inserted
    for an RSVP send -- calendar_replies.outbox_id is the one place that
    link is recorded. The UI reads this to refresh the invitation card and
    the calendar event instead of showing a mail send toast for a message
    the person never composed.

    Args:
        db: The initialized DatabaseConnection
        event: The parsed outbox PostimapEvent

    Returns:
        SSE payload with id and changed, plus status and kind when the row
        still exists, plus itip="reply" when it is an RSVP reply's own send
    """
    from sqlalchemy import select

    from mail_verdict.database.models import CalendarReply, Outbox

    data: dict[str, Any] = {"id": event.id, "changed": list(event.changed)}
    try:
        outbox_id = uuid.UUID(event.id)
    except ValueError:
        return data

    async with db.session() as session:
        result = await session.execute(
            select(Outbox.status, Outbox.kind).where(Outbox.id == outbox_id)
        )
        row = result.one_or_none()
        is_itip_reply = await session.scalar(
            select(CalendarReply.id).where(CalendarReply.outbox_id == outbox_id).limit(1)
        )
    if row is not None:
        data["status"] = row.status
        data["kind"] = row.kind
    if is_itip_reply is not None:
        data["itip"] = "reply"
    return data


async def _dav_collection_kind(db: Any, collection_id: str) -> str | None:
    """
    Whether a dav_collections row is a calendar or an address book --
    what tells a dav_collection/dav_object event apart as calendar.* or
    contact.* on the wire. None if the id doesn't parse or the row is
    already gone (a delete event's own collection can outlive the row it
    named, so a missing kind is not an error here).
    """
    from sqlalchemy import select

    from mail_verdict.database.models import DavCollection

    try:
        collection_uuid = uuid.UUID(collection_id)
    except ValueError:
        return None

    async with db.session() as session:
        kind: str | None = await session.scalar(
            select(DavCollection.kind).where(DavCollection.id == collection_uuid)
        )
    return kind


class _DavObjectEventContext(NamedTuple):
    """What a dav_object event needs from the database to build its SSE payload."""

    kind: str | None
    dtstart: datetime | None
    dtend: datetime | None
    is_recurring: bool | None
    # The object row is gone or tombstoned. Also True where that cannot be
    # told (no readable collection), as an event naming a deleted object
    # must be taken as one.
    removed: bool


async def _dav_object_event_context(db: Any, event: Any) -> _DavObjectEventContext:
    """
    The collection kind (calendar vs. address book) plus, for a calendar
    object, its dtstart/dtend/is_recurring -- one round trip, joining the
    object onto its collection, rather than a second query for the object
    on top of _dav_collection_kind's.

    Every field is None when the collection id doesn't parse, the
    collection row is already gone (a delete event can outlive the
    collection it named, as in _dav_collection_kind), or the object row
    itself is gone (deleted and since purged) -- calendar.object then
    carries null for dtstart/dtend/is_recurring, and a listener falls back
    to treating the change as covering every month. `removed` says whether
    the object is gone or tombstoned, which an update naming `deleted_at`
    does not: it names the column on a restore too.
    """
    from sqlalchemy import select

    from mail_verdict.database.models import DavCollection, DavObject

    empty = _DavObjectEventContext(None, None, None, None, True)
    if not event.collection_id:
        return empty

    try:
        collection_uuid = uuid.UUID(event.collection_id)
        object_uuid = uuid.UUID(event.id)
    except ValueError:
        return empty

    async with db.session() as session:
        row = (
            await session.execute(
                select(
                    DavCollection.kind, DavObject.dtstart, DavObject.dtend,
                    DavObject.is_recurring, DavObject.id.label("object_id"),
                    DavObject.deleted_at,
                )
                .select_from(DavCollection)
                .outerjoin(
                    DavObject,
                    (DavObject.id == object_uuid)
                    & (DavObject.collection_id == DavCollection.id),
                )
                .where(DavCollection.id == collection_uuid)
            )
        ).one_or_none()

    if row is None:
        return empty
    return _DavObjectEventContext(
        row.kind, row.dtstart, row.dtend, row.is_recurring,
        removed=row.object_id is None or row.deleted_at is not None,
    )


_background_tasks: set[asyncio.Task[None]] = set()


def _spawn_background(coro: Coroutine[Any, Any, None]) -> None:
    """Run `coro` beside the listener so a slow job never holds up the next
    event; the set keeps the task referenced until it ends."""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def _mark_deleted_dav_chips(
    db: Any, dav_account_id: uuid.UUID, kind: str | None, object_id: str,
) -> None:
    """Turn the assistant chips of a calendar or contact object deleted
    elsewhere into `missing`; a failure is logged, never raised."""
    from mail_verdict.assistant.store import mark_dav_chips_missing

    try:
        await mark_dav_chips_missing(db, dav_account_id, kind, uuid.UUID(object_id))
    except Exception:
        logger.exception("Marking chips of a deleted calendar object missing failed")


def _resolve_ui_build_dir() -> Path:
    """Where the built UI lives, in a checkout or in the container image."""
    ui_build_dir = Path(__file__).parent.parent.parent / "ui" / "build"
    if not ui_build_dir.exists():
        ui_build_dir = Path("/app/ui/build")
    return ui_build_dir


# Python's mimetypes module does not reliably map every extension to the
# type a browser needs -- whether it does for .mjs depends on the image's
# own /etc/mime.types and Python build, which is exactly the kind of thing
# that differs between a checkout and a container. pdf.js's own worker
# (ui/public/pdf.worker.min.mjs, see scripts/copy-pdf-worker.mjs) is
# served through spa_fallback's static-file branch below, and a wrong
# type there makes the browser refuse to load it as a module worker;
# pdf.js falls back to a blob worker, which this app's CSP (worker-src
# 'self') then blocks too -- silently, previewing PDFs where this map
# is honoured and not where it isn't.
_STATIC_MEDIA_TYPE_OVERRIDES = {".mjs": "text/javascript"}


def _build_fastapi(ui_build_dir: Path) -> FastAPI:
    """Build the FastAPI root app: MCP mount, API routers, SSE route, health."""
    from mail_verdict.api.mcp_tools import mcp as mcp_server

    # FastMCP's session manager runs its own lifespan; mounting it under a
    # parent app does not invoke that lifespan automatically, so the
    # combined lifespan below wraps our own init/teardown inside it.
    mcp_app = mcp_server.http_app(path="/", transport=MCP_TRANSPORT)  # type: ignore[arg-type]

    @asynccontextmanager
    async def combined_lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with mcp_app.lifespan(app):
            async with lifespan(app):
                yield

    # No documents of its own: the root app's routes are the MCP redirect and
    # the web UI, and the API's documents are served behind the gate at
    # /api/openapi.json and /api/docs.
    app = FastAPI(
        title="MailVerdict", lifespan=combined_lifespan,
        openapi_url=None, docs_url=None, redoc_url=None,
    )

    config = get_config()

    # Added first, so it sits innermost of the app's own middleware: its 401
    # and 403 answers still carry the security and CORS headers, and the
    # principal it binds is set in the task that runs routing and every
    # endpoint. OriginCheckMiddleware below is a narrower thing -- not
    # identity, only whether a browser itself says a write crosses origins.
    from mail_verdict.auth.middleware import AuthMiddleware
    from mail_verdict.auth.principal import (
        DatabaseUserDirectory,
        PrincipalResolver,
        init_principal_resolver,
    )
    from mail_verdict.auth.sign_ins import (
        DatabaseSignInStore,
        SignInRegistry,
        init_sign_in_registry,
    )
    from mail_verdict.auth.tokens import TokenVerifier

    resolver = init_principal_resolver(
        PrincipalResolver(
            DatabaseUserDirectory(),
            auto_provision=config.auth.auto_provision,
            cache_seconds=config.auth.principal_cache_seconds,
        )
    )
    sign_ins = init_sign_in_registry(
        SignInRegistry(
            DatabaseSignInStore(),
            app_client_ids=frozenset([config.auth.native_client_id, *config.auth.app_client_ids]),
            native_handle=config.auth.native_sign_in_handle,
            cache_seconds=config.auth.principal_cache_seconds,
        )
    )
    app.add_middleware(
        AuthMiddleware, verifier=TokenVerifier(config.auth), resolver=resolver, sign_ins=sign_ins,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=config.server.cors_origins,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["*"],
    )
    app.add_middleware(OriginCheckMiddleware)

    script_hashes = compute_inline_script_hashes(ui_build_dir)
    app.add_middleware(
        SecurityHeadersMiddleware,
        content_security_policy=build_content_security_policy(script_hashes),
    )

    # Outermost of the app's own middleware (added last, so it wraps every
    # other one -- see Starlette's own add_middleware/build_middleware_stack:
    # each call prepends, and the stack is built by wrapping in reverse).
    # Starlette's own default exclude list already carries text/event-stream,
    # so /api/events -- and any streaming response FastMCP's own transport
    # sets that media type on -- passes through unbuffered and uncompressed;
    # nothing here needs to name that route itself. A message body in the
    # 30-40 KB range is the ordinary case for a thread's JSON, not the
    # exception, so the default 500-byte floor is kept rather than raised.
    app.add_middleware(GZipMiddleware, minimum_size=500)

    # Registered before the mount, because a Mount claims every path at and
    # below its prefix and a route added afterwards is simply unreachable.
    # The mount answers /mcp/ but not /mcp, which is the address the README
    # and every client config give -- and the failure is a 405, which reads
    # as a wrong method rather than a missing slash. 307 preserves the POST
    # and its body.
    @app.api_route("/mcp", methods=["GET", "POST", "DELETE"], include_in_schema=False)
    async def _mcp_slash_redirect(request: Request) -> RedirectResponse:
        return RedirectResponse(url="/mcp/", status_code=307)

    app.mount("/mcp", mcp_app)

    from mail_verdict.api.events import sse_endpoint

    # Registered before the /api mount, because Starlette matches routes in
    # order and a Mount claims every path beneath it: appended afterwards,
    # this route is unreachable and the endpoint answers 404.
    app.router.routes.append(Route("/api/events", sse_endpoint))

    app.mount("/api", build_api_app())

    return app


def build_api_app() -> FastAPI:
    """
    Build the app mounted at /api: every router plus the readiness route.

    Needs no loaded config and no database, so the OpenAPI document can be
    exported without a running server (scripts/export_api_contract.py).
    """
    from mail_verdict.api.routes import all_routers

    # Read from the installed distribution rather than restated here, so the
    # served document cannot drift from the package it describes.
    api_router = FastAPI(title="MailVerdict API", version=__version__)
    for router in all_routers:
        api_router.include_router(router)

    @api_router.get("/health")
    async def health() -> JSONResponse:
        """
        Readiness: the PostIMAP contract is confirmed and the database answers.

        Both checks are bounded by `config.server.readiness_timeout_seconds`,
        and a timeout is treated as busy rather than broken -- a loaded pod
        stays in the Service, which matters at one replica. Only an explicit
        failure takes it out: a database that answers with an error, or that
        was never initialised, is a pod that can serve nothing but 500s.

        Liveness is a separate socket on its own thread, so a slow answer here
        can never get the process restarted.
        """
        global _contract_ok

        timeout = get_config().server.readiness_timeout_seconds
        db_state = "ok"

        try:
            db = get_db_connection()
            if not _contract_ok:
                _contract_ok = await asyncio.wait_for(_check_contract(db), timeout=timeout)
            elif not await asyncio.wait_for(db.health_check(), timeout=timeout):
                db_state = "unreachable"
        except asyncio.TimeoutError:
            # Busy, not broken. Whatever was last established still stands.
            db_state = "slow"
            logger.debug("Readiness probe timed out after %ss", timeout)
        except RuntimeError as e:
            db_state = "unreachable"
            logger.warning("Readiness probe: database not initialised: %s", e)
        except Exception as e:
            db_state = "unreachable"
            logger.warning("Readiness probe error: %s", e, exc_info=False)

        ready = _contract_ok and db_state != "unreachable"
        return JSONResponse(
            status_code=200 if ready else 503,
            content={
                "status": "ready" if ready else "not_ready",
                "postimap_contract": "ok" if _contract_ok else "not confirmed",
                "database": db_state,
                "version": __version__,
            },
        )

    return api_router


def create_app() -> ASGIApp:
    """Create the MailVerdict ASGI application."""
    ui_build_dir = _resolve_ui_build_dir()
    app = _build_fastapi(ui_build_dir)

    if ui_build_dir.exists():
        next_dir = ui_build_dir / "_next"
        if next_dir.exists():
            app.router.routes.append(
                Mount("/_next", app=StaticFiles(directory=str(next_dir)), name="next-assets")
            )

        async def spa_fallback(request: Any) -> FileResponse | JSONResponse:
            """Serve pre-rendered pages and SPA fallback."""
            path = request.path_params.get("path", "")
            if path.startswith("api/") or path.startswith("mcp"):
                return JSONResponse(status_code=404, content={"detail": "Not found"})
            if path:
                # Both candidates get the same containment check. A request
                # path is attacker-controlled, and appending a suffix to it
                # does not make it safe -- ".." still climbs, it just lands
                # on a different file.
                root = ui_build_dir.resolve()

                def _within(candidate: Path) -> bool:
                    """Whether a candidate resolves inside the build directory."""
                    try:
                        return candidate.resolve().is_relative_to(root)
                    except OSError:
                        return False

                exact_file = ui_build_dir / path
                if exact_file.is_file() and _within(exact_file):
                    return FileResponse(
                        str(exact_file),
                        media_type=_STATIC_MEDIA_TYPE_OVERRIDES.get(exact_file.suffix),
                    )
                page_html = ui_build_dir / f"{path}.html"
                if page_html.is_file() and _within(page_html):
                    return FileResponse(str(page_html))
            index = ui_build_dir / "index.html"
            if index.exists():
                return FileResponse(str(index))
            return JSONResponse(status_code=404, content={"detail": "Not found"})

        app.router.routes.append(Route("/{path:path}", spa_fallback))
        logger.info("Static UI served from %s", ui_build_dir)

    logger.info("MCP enabled at /mcp (transport=%s)", MCP_TRANSPORT)
    return app

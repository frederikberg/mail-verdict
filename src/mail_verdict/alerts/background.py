"""Alerts: raised for new mail, reminders and invitations, and resolved."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from datetime import timedelta

from mail_verdict.alerts.calendar_reminders import (
    ReminderProducer,
    build_reminder_delivery_timer,
    init_reminder_producer,
    reset_reminder_producer,
)
from mail_verdict.alerts.dispatch import (
    build_mail_alert_finalizer_timer,
    create_mail_alert_for_arrival,
)
from mail_verdict.alerts.encryption_key import check_encryption_key_once
from mail_verdict.alerts.ownerless import build_ownerless_alert_timer
from mail_verdict.alerts.provider_health import build_provider_alert_timer
from mail_verdict.alerts.resolve import resolve_for_message_event
from mail_verdict.auth.scope import Scope
from mail_verdict.background.registry import Background, Services
from mail_verdict.filing.read_state import mark_read_on_landing
from mail_verdict.postimap.listener import PostimapEvent

logger = logging.getLogger(__name__)


class _Reminders:
    """The reminder producer, known to the code that nudges it."""

    def __init__(self, services: Services) -> None:
        self._services = services
        self.producer = ReminderProducer(
            services.db, services.event_ring,
            sweep_interval_seconds=services.config.alerts.reminder_sweep_interval_seconds,
            lead_days=services.config.alerts.reminder_lead_days,
        )

    async def start(self) -> None:
        """Start producing."""
        init_reminder_producer(self.producer)
        await self.producer.start()
        try:
            await check_encryption_key_once(
                self._services.db, self._services.event_ring, self._services.vapid,
                encryption_key=self._services.config.security.encryption_key,
            )
        except Exception:
            logger.exception("Could not check for a missing encryption key")

    async def stop(self) -> None:
        """Stop producing."""
        await self.producer.stop()
        reset_reminder_producer()


def register(background: Background) -> None:
    """Plug alerts in."""
    services = background.services
    db, event_ring, vapid = services.db, services.event_ring, services.vapid
    reminders = _Reminders(services)

    async def on_mail(_scope: Scope, changes: Sequence[PostimapEvent]) -> None:
        for change in changes:
            if change.op == "insert" and change.origin == "sync":
                # Mail landing in Archive or Trash is read by the time its
                # alert is created, so that alert resolves at birth. The
                # filing reader does the same whenever it gets there.
                await mark_read_on_landing(db, services.settings, change)
                await create_mail_alert_for_arrival(
                    db, event_ring, vapid,
                    account_id=uuid.UUID(change.account_id), message_id=uuid.UUID(change.id),
                    settings_service=services.settings,
                    folder_id=uuid.UUID(change.folder_id) if change.folder_id else None,
                )
            # A row can arrive already read -- the destination half of a move
            # another client made after reading it.
            if change.op == "insert" or "is_seen" in change.changed:
                await resolve_for_message_event(db, event_ring, change.id)

    async def on_calendar(scope: Scope, changes: Sequence[PostimapEvent]) -> None:
        for change in changes:
            changed = uuid.UUID(change.id) if change.type == "dav_object" else None
            reminders.producer.note_user(scope.require_user(), changed)

    async def on_reconnect() -> None:
        reminders.producer.request_sweep()

    background.journal("alerts", on_mail, types=["message"])
    background.journal(
        "reminders", on_calendar, types=["dav_account", "dav_collection", "dav_object"],
    )
    background.on_reconnect(on_reconnect)
    background.service(
        build_mail_alert_finalizer_timer(db, event_ring, vapid, services.settings)
    )
    background.service(build_provider_alert_timer(
        db, event_ring, vapid,
        timedelta(seconds=services.config.providers.suspended_alert_after_seconds),
    ))
    background.service(build_ownerless_alert_timer(db, event_ring, vapid))
    background.service(reminders)
    background.service(build_reminder_delivery_timer(
        db, event_ring, vapid, services.config.alerts.reminder_delivery_interval_seconds,
    ))

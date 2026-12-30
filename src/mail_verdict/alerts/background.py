"""Alerts: raised for new mail, reminders and invitations, and resolved."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Sequence
from datetime import timedelta
from functools import partial

from mail_verdict.alerts import calendar_server
from mail_verdict.alerts.calendar_reminders import (
    ReminderProducer,
    build_reminder_delivery_timer,
    init_reminder_producer,
    reset_reminder_producer,
)
from mail_verdict.alerts.device_approvals import EVERY_SECONDS, settle_approvals
from mail_verdict.alerts.device_approvals import LOCK_KEY as APPROVALS_LOCK_KEY
from mail_verdict.alerts.dispatch import (
    build_mail_alert_finalizer_timer,
    create_mail_alert_for_arrival,
)
from mail_verdict.alerts.encryption_key import check_encryption_key_once
from mail_verdict.alerts.ownerless import build_ownerless_alert_timer
from mail_verdict.alerts.provider_health import build_provider_alert_timer
from mail_verdict.alerts.resolve import resolve_for_message_event
from mail_verdict.auth.scope import Scope
from mail_verdict.auth.ways_in import get_ways_in
from mail_verdict.background.people import opened
from mail_verdict.background.registry import Background, Services
from mail_verdict.filing.read_state import mark_read_on_landing
from mail_verdict.postimap.journal import arrivals_since
from mail_verdict.postimap.listener import PostimapEvent
from mail_verdict.push.wake import LOCK_KEY, TICK_SECONDS, WakeLadder
from mail_verdict.seal.keys import unlocked

logger = logging.getLogger(__name__)

# Names the cursor in the journal.
READER = "alerts"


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


async def announce_mail(
    services: Services, _scope: Scope, changes: Sequence[PostimapEvent],
) -> None:
    """What a line about a mail means for alerts: new mail raises one, mail
    that was read resolves its own. Runs twice without harm."""
    db, event_ring, settings = services.db, services.event_ring, services.settings
    for change in changes:
        if change.op == "insert" and change.origin == "sync":
            # Mail landing in Archive or Trash is read by the time its
            # alert is created, so that alert resolves at birth. The
            # filing reader does the same whenever it gets there.
            await mark_read_on_landing(db, settings, change)
            await create_mail_alert_for_arrival(
                db, event_ring, services.vapid,
                account_id=uuid.UUID(change.account_id), message_id=uuid.UUID(change.id),
                settings_service=settings,
                folder_id=uuid.UUID(change.folder_id) if change.folder_id else None,
            )
        # A row can arrive already read -- the destination half of a move
        # another client made after reading it.
        if change.op == "insert" or "is_seen" in change.changed:
            await resolve_for_message_event(db, event_ring, change.id)


async def announce_missed(services: Services, scope: Scope, account_id: uuid.UUID) -> None:
    """The mail that arrived in a gap of the journal; what was read in it is
    found by the read-state timer."""
    async with services.db.session() as session:
        missed = await arrivals_since(session, READER, account_id)
    await announce_mail(services, scope, missed)


def register(background: Background) -> None:
    """Plug alerts in."""
    services = background.services
    db, event_ring, vapid = services.db, services.event_ring, services.vapid
    reminders = _Reminders(services)

    announce = partial(announce_mail, services)

    async def on_calendar(scope: Scope, changes: Sequence[PostimapEvent]) -> None:
        for change in changes:
            changed = uuid.UUID(change.id) if change.type == "dav_object" else None
            reminders.producer.note_user(scope.require_user(), changed)

    async def missed_changes(scope: Scope, _account_id: uuid.UUID) -> None:
        reminders.producer.note_user(scope.require_user())

    async def on_reconnect() -> None:
        reminders.producer.request_sweep()

    background.journal(
        READER, announce, types=["message"], catch_up=partial(announce_missed, services),
    )
    background.journal(
        "reminders", on_calendar, types=["dav_account", "dav_collection", "dav_object"],
        catch_up=missed_changes,
    )
    background.journal(
        "calendar-refusals", partial(calendar_server.tell_refused, services),
        types=["dav_notification"], catch_up=partial(calendar_server.tell_missed, services),
    )
    background.person_timer(
        "calendar-server", calendar_server.LOCK_KEY,
        partial(
            calendar_server.watch, services,
            threshold=timedelta(
                seconds=services.config.alerts.calendar_waiting_after_seconds,
            ),
        ),
        every_seconds=calendar_server.EVERY_SECONDS,
    )
    background.on_reconnect(on_reconnect)
    background.service(
        build_mail_alert_finalizer_timer(db, event_ring, vapid, services.settings)
    )
    ladder = WakeLadder(db, vapid)
    background.timer(LOCK_KEY, ladder.tick, every_seconds=TICK_SECONDS)

    async def on_waiting_devices(scope: Scope) -> None:
        await settle_approvals(db, scope, event_ring, vapid)

    background.person_timer(
        "device-approvals", APPROVALS_LOCK_KEY, on_waiting_devices, every_seconds=EVERY_SECONDS,
    )
    running: set[asyncio.Task[None]] = set()

    async def tell_now(user_id: uuid.UUID) -> None:
        try:
            if unlocked().vault_of(user_id) is None:
                await ladder.wake(user_id)
                return
            async with opened(db, user_id) as (scope, _):
                await on_waiting_devices(scope)
        except Exception:
            logger.exception(
                "Could not tell of a waiting device", extra={"user_id": str(user_id)},
            )

    def approvals_changed(user_id: uuid.UUID) -> None:
        task = asyncio.create_task(tell_now(user_id), name="device-approval")
        running.add(task)
        task.add_done_callback(running.discard)

    if background.process == "web":
        get_ways_in().on_approvals = approvals_changed
    background.service(build_provider_alert_timer(
        db, event_ring, vapid,
        timedelta(seconds=services.config.providers.suspended_alert_after_seconds),
    ))
    background.service(build_ownerless_alert_timer(db, event_ring, vapid))
    background.service(reminders)
    background.service(build_reminder_delivery_timer(
        db, event_ring, vapid, services.config.alerts.reminder_delivery_interval_seconds,
    ))

"""
A new device asks to be let in: the person's other devices hear of it.

The event stream tells open pages; a phone whose app is closed needs a push. So
each waiting device (`device_approvals`) raises one alert for its person, which
goes the way of every alert -- encrypted for each phone, in the bell -- and is
taken back once the device was let in, refused, withdrawn or timed out. It
names what the device calls itself, never the digits it shows.

`settle_approvals` brings the alerts to what waits. It runs the moment a device
asks or is answered (auth/ways_in.py's `on_approvals`), when a person's keys
arrive and on a timer. A person who is locked cannot be told anything of the
device yet: their devices are woken to unlock, and are told then.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import select, update

from mail_verdict.alerts.dispatch import deliver_alert
from mail_verdict.alerts.resolve import announce_alerts_dismissed
from mail_verdict.config.loader import get_config
from mail_verdict.core.encryption import decrypt
from mail_verdict.database.models import Alert, DeviceApproval
from mail_verdict.database.repository import AlertRepository
from mail_verdict.push.send import PushContent

if TYPE_CHECKING:
    from mail_verdict.api.event_ring import EventRing
    from mail_verdict.auth.scope import Scope
    from mail_verdict.database.connection import DatabaseConnection
    from mail_verdict.push.vapid import VapidKeyRepository

LOCK_KEY = 761_041_001
# A request lives ten minutes: this is how long after its end its banner stays.
EVERY_SECONDS = 30.0

ALERT_KIND = "device_approval"
URL = "/settings?section=security"


async def settle_approvals(
    db: DatabaseConnection, scope: Scope, event_ring: EventRing | None,
    vapid: VapidKeyRepository | None,
) -> None:
    """Tell a person of each device that waits, and take back what is settled.

    Args:
        db: Database connection
        scope: The person, with their content open
        event_ring: Where open pages hear of it
        vapid: This server's Web Push identity
    """
    user_id, now = scope.require_user(), datetime.now(UTC)
    async with db.session() as session:
        waiting = (await session.scalars(
            select(DeviceApproval).where(
                DeviceApproval.user_id == user_id, DeviceApproval.state == "waiting",
                DeviceApproval.expires_at > now,
            )
        )).all()
        settled = (await session.scalars(
            update(Alert).where(
                Alert.kind == ALERT_KIND, Alert.user_id == user_id,
                Alert.dismissed_at.is_(None),
                Alert.object_id.not_in([device.id for device in waiting]),
            ).values(dismissed_at=now).returning(Alert.id)
            .execution_options(synchronize_session=False)
        )).all()
    if settled:
        await announce_alerts_dismissed(db, event_ring, settled)
    for device in waiting:
        name = (
            decrypt(device.label, get_config().security.encryption_key) if device.label
            else "A phone" if device.kind == "phone" else "A browser"
        )
        alert = await AlertRepository(db).create_user_alert(
            user_id=user_id, kind=ALERT_KIND, dedupe_key=f"device-approval:{device.id}",
            title="Let this device in?",
            body=f"{name} asks for your mail. Type the two digits it shows, or say no.",
            url=URL, object_id=device.id,
        )
        if alert is not None:
            await deliver_alert(db, event_ring, vapid, alert, PushContent(
                fields={"approval_id": str(device.id)},
                ttl_seconds=max(int((device.expires_at - now).total_seconds()), 1),
            ))

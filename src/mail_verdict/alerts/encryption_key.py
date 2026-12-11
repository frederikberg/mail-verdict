"""
Raising an alert for a server started without an encryption key.

The assistant keeps the passwords typed into a setup chat only encrypted, so
without `security.encryption_key` nobody can add or repair an account through
it: the add-account screen falls back to the form and says the server is not
set up for it. Only an admin can change that, and nothing else would tell
them, so the admins get one alert.

The key comes from configuration, which changes only with a restart, so this
runs once at startup: without a key it raises the alert (once, by its dedupe
key), with one it dismisses an alert still open from before and frees the
dedupe key, so a key removed later alerts the admins again.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from sqlalchemy import String, cast, update

from mail_verdict.alerts.dispatch import deliver_alert
from mail_verdict.alerts.resolve import announce_alerts_dismissed
from mail_verdict.database.models import Alert
from mail_verdict.database.repository import AlertRepository

if TYPE_CHECKING:
    from mail_verdict.api.event_ring import EventRing
    from mail_verdict.database.connection import DatabaseConnection
    from mail_verdict.push.vapid import VapidKeyRepository

logger = logging.getLogger(__name__)

ALERT_KIND = "encryption_key_missing"
DEDUPE_KEY = "encryption-key-missing"


async def check_encryption_key_once(
    db: DatabaseConnection,
    event_ring: EventRing | None,
    vapid_repo: VapidKeyRepository | None,
    *,
    encryption_key: str,
) -> None:
    """Alert the admins when there is no encryption key; dismiss that alert
    once there is one."""
    if encryption_key:
        async with db.session() as session:
            dismissed = list((await session.execute(
                update(Alert)
                .where(Alert.kind == ALERT_KIND, Alert.dismissed_at.is_(None))
                .values(dismissed_at=datetime.now(timezone.utc))
                .returning(Alert.id)
            )).scalars().all())
            # The alert stays as a record under a key of its own.
            await session.execute(
                update(Alert)
                .where(Alert.kind == ALERT_KIND, Alert.dedupe_key == DEDUPE_KEY)
                .values(dedupe_key=DEDUPE_KEY + ":" + cast(Alert.id, String))
            )
        if dismissed:
            await announce_alerts_dismissed(db, event_ring, dismissed)
        return
    alert = await AlertRepository(db).create_instance_alert(
        kind=ALERT_KIND,
        dedupe_key=DEDUPE_KEY,
        title="Accounts cannot be added through the assistant",
        body=(
            "This server has no encryption key, so the assistant cannot keep the passwords "
            "typed into it and adding an account falls back to the form. Set ENCRYPTION_KEY "
            "(security.encryption_key) and restart."
        ),
    )
    if alert is None:
        return
    logger.warning("No encryption key is configured")
    await deliver_alert(db, event_ring, vapid_repo, alert)

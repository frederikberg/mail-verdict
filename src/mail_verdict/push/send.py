"""
Sending an alert to every push subscription of its audience that wants it.

Generic over alert kind on purpose -- a mail alert (delivered immediately,
folder-scoped), a stuck-send alert, a calendar reminder and an invitation all
end here, so there is one place that knows about subscriptions and one cleanup
rule per transport: a subscription its push service or relay says will
never accept another push is deleted, anything else is stamped failed_at
and left for the next alert.

Two transports. A browser ("webpush") is sent the alert over Web Push,
signed with this server's VAPID key (push/vapid.py): a 404 or 410 from the
push service is its own protocol-level unsubscribe signal (RFC 8030 s7). It
connects only to public addresses (push/endpoint_guard.py); an endpoint
that is not, or cannot be reached at all, is a failed send like any other.
A phone app ("native") is sent an envelope sealed with its own content key
(push/envelope.py) through its push relay (push/relay.py), carrying its
user's badge (alerts/badge.py) and that user's alerts recently resolved
(mail read elsewhere, a chat no longer waiting, a reminder that stopped
mattering, the last also by its reminder id), so the phone can withdraw
those banners. A reminder or invitation is named only to a device whose
own switch for that kind is on (repository.withdrawn_kinds): only such a
device can be showing one, and an app build that predates reminders cannot
read a reminder id. Each transport's credential is fetched
only when a row of that transport is about to be sent to.

A push lives _TTL_SECONDS unless its producer hands over PushContent: the
keys of its kind beside the common ones, and a life of its own (a calendar
reminder's, alerts/calendar_reminders.py). A browser's or UnifiedPush
device's message carries the alert's kind and the same keys.

Read-sync: a UnifiedPush helper-app device (a webpush row registered with
`read_sync`, never a browser) is sent `{"type": "read-sync", "resolved": [alert
ids, then reminder ids]}` over Web Push (send_read_sync_webpush), the ids being
the tags of the notifications it should withdraw.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import aiohttp
from pywebpush import WebPushException, webpush_async

from mail_verdict.alerts.badge import badge_count
from mail_verdict.alerts.instance_text import words
from mail_verdict.auth.scope import Scope
from mail_verdict.config import get_config
from mail_verdict.core.encryption import EncryptionError
from mail_verdict.database.repository import (
    AlertRepository,
    PushSubscriptionRepository,
    withdrawn_kinds,
)
from mail_verdict.push.browser import open_address
from mail_verdict.push.endpoint_guard import PublicOnlyConnector
from mail_verdict.push.envelope import (
    MAX_RESOLVED_IDS,
    MAX_RESOLVED_REMINDER_IDS,
    alert_payload,
    seal_payload,
)
from mail_verdict.push.relay import RelayOutcome
from mail_verdict.push.vapid import VapidUnavailableError
from mail_verdict.seal.keys import ring_for, unsealed
from mail_verdict.settings.service import get_settings_service

if TYPE_CHECKING:
    from mail_verdict.database.connection import DatabaseConnection
    from mail_verdict.database.models import Alert, PushSubscription
    from mail_verdict.push.relay import RelayClient
    from mail_verdict.push.vapid import VapidKeyRepository

logger = logging.getLogger(__name__)

# VAPID's `sub` claim is informational to the push service (who to
# contact about abuse), never seen by a subscriber and not part of the
# cryptography -- a fixed, non-identifying value avoids this needing a
# deployment-specific setting.
_VAPID_SUBJECT = "mailto:push@localhost"

# An alert is time-sensitive: a push service still retrying delivery five
# minutes from now is not useful the way the in-app alert, already
# delivered before this runs, was immediately.
_TTL_SECONDS = 300

# How far back a native push reaches for mail alerts resolved elsewhere.
_RESOLVED_WITHIN = timedelta(hours=24)


@dataclass(frozen=True)
class PushContent:
    """What an alert's push carries beyond the alert row itself.

    Attributes:
        fields: Keys of the alert's kind, added to the sealed payload and
            to the Web Push message
        ttl_seconds: How long a push service or relay may hold it
        folder_ids: For one line about several mails, the folders they are in
    """

    fields: Mapping[str, Any] = field(default_factory=dict)
    ttl_seconds: int = _TTL_SECONDS
    folder_ids: Sequence[uuid.UUID] = ()


class PushUnavailableError(Exception):
    """A subscription's transport cannot send from this server: no
    ENCRYPTION_KEY, native push disabled, or its relay no longer allowed."""


async def dispatch_push_for_alert(
    db: DatabaseConnection,
    vapid_repo: VapidKeyRepository,
    alert: Alert,
    audience: str,
    *,
    folder_id: uuid.UUID | None,
    relay: RelayClient | None,
    content: PushContent | None = None,
    invitation_raised: bool = False,
) -> None:
    """
    Push `alert` to every subscription of its audience eligible for it.

    Never raises: an unconfigured ENCRYPTION_KEY or a subscriber's own
    outage must never affect the alert row or the in-app SSE path, both
    already delivered by the caller before this is reached.

    Args:
        db: Database connection
        vapid_repo: This server's VAPID identity, for browser rows
        alert: The alert to send -- already inserted and, for a "mail"
            alert, already delivered_at-stamped
        audience: Whose devices (alerts/audience.py)
        folder_id: The message's folder, threaded through rather than
            re-queried, for a "mail" alert's per-subscription folder
            filter. Ignored for other kinds.
        relay: The relay client for native rows; None skips them
        content: The keys and life of the alert's kind, if it has any
        invitation_raised: For a "mail" alert, that its message raised an
            invitation alert, which a device taking invitations gets instead
    """
    repo = PushSubscriptionRepository(db)
    subscriptions = await repo.list_for_alert(
        audience, kind=alert.kind, folder_id=folder_id, invitation_raised=invitation_raised,
        folder_ids=content.folder_ids if content is not None else (),
    )
    if not subscriptions:
        return

    results = await asyncio.gather(
        *(
            send_to_subscription(db, vapid_repo, relay, alert, sub, content)
            for sub in subscriptions
        ),
        return_exceptions=True,
    )
    for result in results:
        if isinstance(result, PushUnavailableError):
            continue
        if isinstance(result, BaseException):
            logger.error("Unexpected error sending push to a subscription", exc_info=result)


async def send_to_subscription(
    db: DatabaseConnection,
    vapid_repo: VapidKeyRepository,
    relay: RelayClient | None,
    alert: Alert,
    sub: PushSubscription,
    content: PushContent | None = None,
) -> RelayOutcome:
    """
    Send one alert to one subscription and record the outcome on its row.

    Args:
        db: Database connection
        vapid_repo: This server's VAPID identity, for a browser row
        relay: The relay client, for a native row
        alert: What to send -- need not be a stored row
        sub: The subscription
        content: The keys and life of the alert's kind; None for the
            common ones and _TTL_SECONDS

    Returns:
        The outcome, already applied to the row

    Raises:
        PushUnavailableError: This row's transport cannot send from here
    """
    repo = PushSubscriptionRepository(db)
    content = content or PushContent()
    if sub.transport == "native":
        outcome = await _send_native(db, relay, alert, sub, content)
    else:
        outcome = await _send_webpush(vapid_repo, alert, sub, content)

    if outcome is RelayOutcome.DELIVERED:
        await repo.mark_seen(sub.id)
    elif outcome is RelayOutcome.GONE:
        await repo.delete(sub.id)
    else:
        await repo.mark_failed(sub.id)
    return outcome


async def _send_webpush(
    vapid_repo: VapidKeyRepository, alert: Alert, sub: PushSubscription, content: PushContent,
) -> RelayOutcome:
    title, body = words(alert)
    message: dict[str, Any] = {
        "title": title or "MailVerdict", "body": body, "url": alert.url,
        # The same id the SSE-driven in-app notification tags itself
        # with (see live-notifications.ts) -- a page open and
        # subscribed at once gets one OS notification, not two,
        # because same-tag notifications from the same origin
        # replace one another and that page raises its own through
        # this service worker for exactly that reason.
        "tag": str(alert.id),
        "kind": alert.kind,
    }
    for key, value in content.fields.items():
        if key in message or key == "type":
            raise ValueError(f"{key!r} is a key every Web Push message carries")
        message[key] = value
    return await post_webpush(vapid_repo, sub, message, ttl_seconds=content.ttl_seconds)


async def send_read_sync_webpush(
    db: DatabaseConnection, vapid_repo: VapidKeyRepository, audience: str,
) -> None:
    """
    Tell every read-sync Web Push device of an audience which alerts were read
    elsewhere, so it withdraws their notifications. Each device gets its
    own user's recently resolved alerts of the kinds it can be showing
    (_resolved_for); a failed send is stamped on its row and a gone one
    deleted, as for an alert.
    """
    repo = PushSubscriptionRepository(db)
    rows = await repo.list_webpush(audience)
    if not rows:
        return
    # Devices of one user with the same switches are told the same list.
    known: dict[tuple[uuid.UUID, tuple[str, ...]], list[str]] = {}
    resolved_per_row: list[list[str]] = []
    for sub in rows:
        key = (sub.user_id, withdrawn_kinds(sub))
        if key not in known:
            alert_ids, reminder_ids = await _resolved_for(db, await _scope_of(db, sub), sub)
            known[key] = [*(str(a) for a in alert_ids), *reminder_ids]
        resolved_per_row.append(known[key])
    outcomes = await asyncio.gather(
        *(
            post_webpush(vapid_repo, sub, {"type": "read-sync", "resolved": resolved})
            for sub, resolved in zip(rows, resolved_per_row)
        ),
        return_exceptions=True,
    )
    for sub, outcome in zip(rows, outcomes):
        if isinstance(outcome, PushUnavailableError):
            continue
        if isinstance(outcome, BaseException):
            logger.error(
                "Unexpected error sending read-sync to a subscription", exc_info=outcome,
            )
        elif outcome is RelayOutcome.DELIVERED:
            await repo.mark_seen(sub.id)
        elif outcome is RelayOutcome.GONE:
            await repo.delete(sub.id)
        else:
            await repo.mark_failed(sub.id)


async def post_webpush(
    vapid_repo: VapidKeyRepository, sub: PushSubscription, message: dict[str, Any],
    *, ttl_seconds: int = _TTL_SECONDS,
) -> RelayOutcome:
    """
    Send one Web Push message and say what came of it.

    Raises:
        PushUnavailableError: This server cannot sign one
    """
    try:
        vapid = await vapid_repo.get_or_create()
    except VapidUnavailableError as exc:
        raise PushUnavailableError(str(exc)) from exc

    payload = json.dumps(message)
    try:
        address = open_address(sub)
    except EncryptionError:
        logger.warning(
            "Browser subscription unreadable under the current ENCRYPTION_KEY, removing it",
            extra={"subscription_id": str(sub.id)},
        )
        return RelayOutcome.GONE
    try:
        async with aiohttp.ClientSession(connector=PublicOnlyConnector()) as session:
            await webpush_async(
                subscription_info=address,
                data=payload,
                vapid_private_key=vapid,
                vapid_claims={"sub": _VAPID_SUBJECT},
                ttl=ttl_seconds,
                timeout=get_config().push.webpush_timeout_seconds,
                aiohttp_session=session,
            )
    except WebPushException as exc:
        return RelayOutcome.GONE if exc.status_code in (404, 410) else RelayOutcome.FAILED
    except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as exc:
        logger.warning("Web Push to subscription %s could not be sent: %s", sub.id, exc)
        return RelayOutcome.FAILED
    return RelayOutcome.DELIVERED


async def _send_native(
    db: DatabaseConnection,
    relay: RelayClient | None,
    alert: Alert,
    sub: PushSubscription,
    content: PushContent,
) -> RelayOutcome:
    if relay is None or not relay.allows(sub.relay_url):
        raise PushUnavailableError("native push is unavailable for this subscription")
    assert sub.installation_id is not None
    # An alert of the instance goes to several people, each with keys of their own.
    ring = ring_for(sub.user_id, frozenset())
    if ring is None:
        raise PushUnavailableError("the device's person is locked")
    with unsealed(ring):
        key = await PushSubscriptionRepository(db).content_key(sub.id)
    if key is None:
        raise PushUnavailableError("the device was just removed")
    try:
        ticket = relay.open_ticket(sub)
    except EncryptionError:
        # Stored under an ENCRYPTION_KEY this server no longer has -- the
        # row can never be sent to again; the app re-registers.
        logger.warning(
            "Native subscription unreadable under the current ENCRYPTION_KEY, removing it",
            extra={"subscription_id": str(sub.id)},
        )
        return RelayOutcome.GONE

    # The device's user: their badge, and their alerts to withdraw.
    scope = await _scope_of(db, sub)
    badge = await badge_count(db, get_settings_service(), scope, subscription=sub)
    resolved, resolved_reminders = await _resolved_for(db, scope, sub)
    payload = alert_payload(
        alert, badge=badge, resolved=resolved, resolved_reminders=resolved_reminders,
        details=content.fields,
    )
    blob = seal_payload(payload, key, sub.installation_id)
    return await relay.send_alert(
        sub, ticket=ticket, blob=blob, collapse_id=str(alert.id),
        ttl_seconds=content.ttl_seconds,
    )


async def _scope_of(db: DatabaseConnection, sub: PushSubscription) -> Scope:
    """The scope of a device's user, or the system's for a device of nobody."""
    return await Scope.for_user(db, sub.user_id) if sub.user_id is not None else Scope.system()


async def _resolved_for(
    db: DatabaseConnection, scope: Scope, sub: PushSubscription,
) -> tuple[list[uuid.UUID], list[str]]:
    """
    What a push asks one device to withdraw: its user's alerts resolved
    lately, of the kinds the device can be showing (withdrawn_kinds), then
    reminder ids, only for a device that takes reminders.

    Returns:
        The alert ids and the reminder ids, newest first
    """
    kinds = withdrawn_kinds(sub)
    alerts = AlertRepository(db)
    alert_ids = await alerts.recently_resolved(
        scope, kinds=kinds, limit=MAX_RESOLVED_IDS, within=_RESOLVED_WITHIN,
    )
    reminder_ids = (
        await alerts.recently_resolved_reminder_ids(
            scope, limit=MAX_RESOLVED_REMINDER_IDS, within=_RESOLVED_WITHIN,
        )
        if "reminder" in kinds else []
    )
    return alert_ids, reminder_ids

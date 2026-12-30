"""
What did not reach a person's calendar server, told in their bell.

An event or contact is shown the moment it is entered and written to the
server behind it. Two things can keep it from getting there, and neither is
seen on the entry by somebody who has gone on to something else:

- The server refused it (`calendar_refused`). PostIMAP writes one
  dav_notifications row per refusal, and each raises one alert that names the
  entry and says where what was written is now. It is withdrawn once the row
  is acknowledged, which the person's next change of the entry does
  (postimap/actions.py).
- The server does not answer (`calendar_waiting`). Everything entered waits,
  for days if need be, and one alert says so once it has waited for a while.
  It is withdrawn when nothing waits any more (`dav_accounts.waiting_since`).

Both belong to the owner of the calendar account, about no mail account, and
go out on the System channel (push/channels.py).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from datetime import UTC, date, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import func, select, update
from sqlalchemy.orm import defer

from mail_verdict.alerts.dispatch import deliver_alert
from mail_verdict.alerts.resolve import announce_alerts_dismissed
from mail_verdict.calendar import ical
from mail_verdict.calendar.reminders import zone_for
from mail_verdict.database.models import (
    Alert,
    DavAccount,
    DavCollection,
    DavNotification,
    DavObject,
)
from mail_verdict.database.repository import AlertRepository, PushSubscriptionRepository

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from mail_verdict.auth.scope import Scope
    from mail_verdict.background.registry import Services
    from mail_verdict.postimap.listener import PostimapEvent

logger = logging.getLogger(__name__)

REFUSED = "calendar_refused"
WAITING = "calendar_waiting"
LOCK_KEY = 761_041_002
EVERY_SECONDS = 60.0

_REFUSED_PREFIX = "calendar-refused:"
# What a gap in the journal can hide is no older than its lines get.
_LOOK_BACK = timedelta(days=30)

_WHY = {
    "sign_in_refused": "the server refused the password",
    "host_unreachable": "the server could not be reached",
    "timeout": "the server did not answer in time",
    "tls_failed": "no secure connection to the server was possible",
    "too_large": "it is too large for the server",
    "not_found": "its calendar or address book is not on the server",
    "conflict": "the server already has one like it",
    "internal": "something went wrong on this server",
}


async def tell_refused(
    services: Services, scope: Scope, changes: Sequence[PostimapEvent],
) -> None:
    """The journal's handler: one alert per refusal. Runs twice without harm."""
    for change in changes:
        if change.op == "insert":
            await _tell_one(services, scope, int(change.id))


async def tell_missed(services: Services, scope: Scope, dav_account_id: uuid.UUID) -> None:
    """The refusals in a gap of the journal; those told already stay told once."""
    async with services.db.session() as session:
        missed = (await session.scalars(
            select(DavNotification.id).where(
                DavNotification.account_id == dav_account_id,
                DavNotification.acknowledged_at.is_(None),
                DavNotification.created_at > func.now() - _LOOK_BACK,
            ).order_by(DavNotification.id)
        )).all()
    for notification_id in missed:
        await _tell_one(services, scope, notification_id)


async def _tell_one(services: Services, scope: Scope, notification_id: int) -> None:
    async with services.db.session() as session:
        notice = await session.scalar(
            select(DavNotification).where(
                DavNotification.id == notification_id,
                scope.dav_account_filter(DavNotification.account_id),
                DavNotification.acknowledged_at.is_(None),
            )
        )
        if notice is None:
            return
        entry = await session.scalar(select(DavObject).where(DavObject.id == notice.object_id))
        kind = entry.kind if entry is not None else await session.scalar(
            select(DavCollection.kind).where(DavCollection.id == notice.collection_id)
        )
        url = await _where(session, services, scope, entry, kind)
    title, body = _words(notice, entry, is_contacts=kind == "addressbook")
    await _raise(
        services, scope, REFUSED, f"{_REFUSED_PREFIX}{notification_id}", title, body, url,
        notice.object_id,
    )


def _words(
    notice: DavNotification, entry: DavObject | None, *, is_contacts: bool,
) -> tuple[str, str]:
    """What happened, and where what the person wrote is now."""
    name = (notice.detail or {}).get("summary") or "(no title)"
    if entry is None and notice.object_id is None:
        what = "address book" if is_contacts else "calendar"
    else:
        what = "contact" if is_contacts else "event"
    server = "contacts server" if is_contacts else "calendar server"
    if notice.reverted_at is not None:
        if notice.error_class == "not_found":
            return (
                f"This {what} was removed on the {server}",
                f"“{name}” is gone there, so your change to it was not kept.",
            )
        kept = "It was not deleted" if notice.action == "delete" else "Your change was not kept"
        return (
            f"The {server} has a newer version",
            f"“{name}” was changed there meanwhile. {kept}; you see the server's version now.",
        )
    why = _WHY.get(notice.error_class or "", f"the {server} refused it")
    if notice.action in ("delete", "rmcol"):
        return (
            f"The {what} was not deleted",
            f"“{name}”: {why}. It is still on the server and comes back here.",
        )
    if entry is not None and entry.deleted_at is not None:
        # The server's own entry of the same identity is shown instead.
        return f"The {what} was not saved", f"“{name}”: {why}. You see the server's version."
    if notice.action == "put":
        return (
            f"The {what} was not saved on the {server}",
            f"“{name}”: {why}. What you wrote is kept here only. Save it again to try once more.",
        )
    return f"A change of your {what} did not reach the {server}", f"“{name}”: {why}."


async def _where(
    session: AsyncSession, services: Services, scope: Scope, entry: DavObject | None,
    kind: str | None,
) -> str:
    """The page that shows it: an event's day, else the calendar or the contacts."""
    if kind == "addressbook":
        return "/contacts"
    day = None if entry is None else await _day(services, scope, entry)
    return "/calendar" if day is None else f"/calendar?view=day&date={day.isoformat()}"


async def _day(services: Services, scope: Scope, entry: DavObject) -> date | None:
    start, all_day = entry.dtstart, entry.all_day
    if start is None:
        # Never on the server: its columns are filled in when it lands there.
        try:
            master, _ = ical.parse_master_and_exceptions(entry.data)
        except ValueError:
            return None
        start, all_day = master.dtstart, master.all_day
    if start is None:
        return None
    if all_day:
        return start.astimezone(UTC).date()
    stored = await PushSubscriptionRepository(services.db).latest_time_zone(scope.require_user())
    return start.astimezone(zone_for(None, stored)).date()


async def watch(services: Services, scope: Scope, *, threshold: timedelta) -> None:
    """One person's timer: tell of what waits longer than `threshold`, and
    withdraw what is settled."""
    db = services.db
    user_id = scope.require_user()
    async with db.session() as session:
        told = (await session.execute(
            select(Alert.id, Alert.kind, Alert.dedupe_key, Alert.object_id).where(
                Alert.user_id == user_id, Alert.kind.in_((REFUSED, WAITING)),
                Alert.dismissed_at.is_(None),
            )
        )).all()
        refusals = {
            int(a.dedupe_key.removeprefix(_REFUSED_PREFIX)): a.id
            for a in told if a.kind == REFUSED
        }
        # Gone with its account is settled too.
        open_ones = set((await session.scalars(
            select(DavNotification.id).where(
                DavNotification.id.in_(refusals), DavNotification.acknowledged_at.is_(None),
            )
        )).all())
        waits = (await session.scalars(
            select(DavAccount).options(defer(DavAccount.connection)).where(
                scope.dav_account_filter(DavAccount.id), DavAccount.waiting_since.is_not(None),
            )
        )).all()
        still = {account.id for account in waits}
        settled = [refusals[n] for n in refusals.keys() - open_ones] + [
            a.id for a in told if a.kind == WAITING and a.object_id not in still
        ]
        if settled:
            await session.execute(
                update(Alert).where(Alert.id.in_(settled)).values(dismissed_at=func.now())
                .execution_options(synchronize_session=False)
            )
        long = set((await session.scalars(
            select(DavAccount.id).where(
                DavAccount.id.in_(still), DavAccount.waiting_since < func.now() - threshold,
            )
        )).all())
    if settled:
        await announce_alerts_dismissed(db, services.event_ring, settled)
    for account in waits:
        if account.id in long:
            await _tell_waiting(services, scope, account)


async def _tell_waiting(services: Services, scope: Scope, account: DavAccount) -> None:
    assert account.waiting_since is not None
    if account.state_error_class == "sign_in_refused":
        title = "Your calendar server refuses the password"
        until = "goes out once the password is right"
    else:
        title = "Your calendar server does not answer"
        until = "goes out by itself once the server answers"
    await _raise(
        services, scope, WAITING,
        f"calendar-waiting:{account.id}:{int(account.waiting_since.timestamp())}", title,
        f"{account.name}: what you entered since then waits here and {until}.",
        "/settings/accounts", account.id,
    )


async def _raise(
    services: Services, scope: Scope, kind: str, dedupe_key: str, title: str, body: str,
    url: str, object_id: uuid.UUID | None,
) -> None:
    alert = await AlertRepository(services.db).create_user_alert(
        user_id=scope.require_user(), kind=kind, dedupe_key=dedupe_key, title=title, body=body,
        url=url, object_id=object_id,
    )
    if alert is not None:
        await deliver_alert(services.db, services.event_ring, services.vapid, alert)

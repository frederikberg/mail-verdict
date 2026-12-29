"""
Invitation mails as invitation alerts: a new invitation, a change or a
cancellation notifies as what it is, instead of as new mail, on a device that
takes invitations (push_subscriptions.invitations_enabled).

An invitation alert is the mail alert of its message in other words. It is
raised when that mail alert is delivered (alerts/dispatch.py), so it waits
for the pipeline as the mail alert does, names the folder the mail is in by
then, and a mail whose alert resolved before delivery (read, gone) raises
nothing. Its row is the mail alert's sibling: dedupe_key
`invitation:<account id>:<msg_key>`, the same message, account, folder, owner
and url, so the folder filter, the mail channel's mute and the read-state
resolution (alerts/resolve.py) are the mail alert's own. A device that takes
invitations gets it instead of the mail alert; every other device gets the
mail alert (PushSubscriptionRepository.list_for_alert). A row is written only
for a person with at least one such device.

What the mail is comes from its calendar_intake row (calendar/intake.py),
read with CalendarIntakeRepository.get_by_account_msg_key:

- `imported`: a new invitation, in a calendar (or, when the server refused
  the import, in none);
- `pending_review` after a REQUEST: a change; after a CANCEL: a
  cancellation, of an event the calendar holds;
- `unlinked`: a new invitation that reached no calendar;
- anything else -- a guest's reply (`updated`), `ignored`, `ignored_stale`,
  `unauthorized`, an import still `pending` -- raises none, and the mail
  alert goes to every device.

It is raised only while its item waits for the person, as api/invitations.py's
open_invitations() says: an item set aside, from spam (in Junk, or a spam
verdict), or that cannot be answered raises none, and the mail alert goes to
every device. Its overlap is the first event find_overlaps() names.

settle_user() dismisses a person's invitation alerts whose item no longer
waits -- answered, applied, set aside, from spam, over -- and every one but
the newest about the same event (a change arriving while the invitation is
still shown replaces it). Mail read or gone dismisses it through
alerts/resolve.py. The reminder producer (alerts/calendar_reminders.py) runs
settle_user for a person whose calendar changed on the DAV side and, on its
sweep, for everyone with an invitation alert still open.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import func, select, update

from mail_verdict.alerts.calendar_text import person_zone, span_text
from mail_verdict.alerts.resolve import announce_alerts_dismissed
from mail_verdict.auth.scope import Scope
from mail_verdict.calendar.repository import CalendarIntakeRepository, event_item, mail_item
from mail_verdict.database.models import Alert
from mail_verdict.database.repository import (
    INVITATION_DEDUPE_PREFIX,
    AlertRepository,
    PushSubscriptionRepository,
)
from mail_verdict.push.send import PushContent

if TYPE_CHECKING:
    from mail_verdict.api.event_ring import EventRing
    from mail_verdict.api.schemas import InvitationItemOut
    from mail_verdict.database.connection import DatabaseConnection
    from mail_verdict.database.models import CalendarIntake

logger = logging.getLogger(__name__)

KIND = "invitation"

Notification = Literal["new", "change", "cancellation"]


@dataclass(frozen=True)
class Raised:
    """An invitation alert just written, and what its push carries.

    Attributes:
        alert: The delivered row
        content: The invitation's keys for the push
        superseded: Older invitation alerts about the same event this one
            dismissed
    """

    alert: Alert
    content: PushContent
    superseded: list[uuid.UUID]


@dataclass(frozen=True)
class OpenAlert:
    """An invitation alert nobody has dismissed yet, with its mail's intake row."""

    id: uuid.UUID
    object_id: uuid.UUID | None
    created_at: datetime
    intake: CalendarIntake | None


# ---------------------------------------------------------------- the pure rules


def notification_for(status: str, method: str) -> Notification | None:
    """What an invitation mail notifies as, by its intake outcome; None for
    a mail that notifies as mail."""
    if status in ("imported", "unlinked"):
        return "new"
    if status == "pending_review":
        return "cancellation" if method == "CANCEL" else "change"
    return None


def waiting_items(items: Iterable[InvitationItemOut]) -> dict[str, InvitationItemOut]:
    """The items that wait, by key: neither set aside nor from spam -- what
    the invitations list counts."""
    return {i.item: i for i in items if not i.set_aside and not i.from_spam}


def item_of_mail(
    intake: CalendarIntake, waiting: Mapping[str, InvitationItemOut],
) -> InvitationItemOut | None:
    """The waiting item an invitation mail is: its own mail item (a change,
    a cancellation, one in no calendar or refused), else, for an imported
    invitation, the answer owed on its event."""
    item = waiting.get(mail_item(intake.account_id, intake.msg_key))
    if item is None and intake.status == "imported" and intake.object_id is not None:
        item = waiting.get(event_item(intake.object_id))
    return item


def own_item(alert_object_id: uuid.UUID | None, intake: CalendarIntake | None) -> str | None:
    """
    The item key an invitation alert stays live for, read from its mail's
    intake row as it is now; None once the mail no longer notifies at all
    (a change or cancellation that was applied).

    An alert raised for an event in a calendar follows the answer owed on
    that event; any other follows its mail item, so an invitation in no
    calendar that the person imported by hand no longer waits.
    """
    if intake is None or notification_for(intake.status, intake.method) is None:
        return None
    if intake.status == "imported" and alert_object_id is not None:
        return event_item(alert_object_id) if intake.object_id == alert_object_id else None
    return mail_item(intake.account_id, intake.msg_key)


def settled(alerts: Iterable[OpenAlert], waiting: Iterable[str]) -> list[uuid.UUID]:
    """
    The open invitation alerts to dismiss: those whose item no longer waits,
    and every one but the newest about the same event.
    """
    waiting = set(waiting)
    live: list[OpenAlert] = []
    gone: list[uuid.UUID] = []
    for alert in alerts:
        if own_item(alert.object_id, alert.intake) in waiting:
            live.append(alert)
        else:
            gone.append(alert.id)
    newest: dict[uuid.UUID, OpenAlert] = {}
    for alert in live:
        if alert.object_id is None:
            continue
        current = newest.get(alert.object_id)
        if current is None or (alert.created_at, alert.id) > (current.created_at, current.id):
            newest[alert.object_id] = alert
    gone.extend(
        a.id for a in live if a.object_id is not None and newest[a.object_id].id != a.id
    )
    return gone


def organizer_name(item: InvitationItemOut) -> str | None:
    """Who the invitation is from: the organizer's name, else their address,
    else the mail's sender."""
    if item.organizer is not None:
        return item.organizer.cn or item.organizer.email
    return item.from_addr


def fallback_text(
    notification: Notification, item: InvitationItemOut, overlap: str | None,
    zone: tzinfo, now: datetime,
) -> tuple[str, str]:
    """
    The title and body a push carries for a phone that cannot open it:
    `Mira Klein invited you` / `Quarterly planning Q1 · Mon 21 Dec, 15:30 -
    16:30 · overlaps Dentist`; a change says `now` before its new time, an
    invitation in no calendar ends `not in a calendar yet`.
    """
    who = organizer_name(item)
    if notification == "new":
        title = f"{who} invited you" if who else "New invitation"
    elif notification == "change":
        title = f"{who} changed an event" if who else "An event changed"
    else:
        title = f"{who} cancelled an event" if who else "An event was cancelled"
    when = span_text(item.start, item.end, item.all_day, zone, now)
    parts = [item.summary or "(no title)", f"now {when}" if notification == "change" else when]
    if overlap is not None and notification != "cancellation":
        parts.append(f"overlaps {overlap}")
    if notification == "new" and item.object_id is None:
        parts.append("not in a calendar yet")
    return title, " · ".join(parts)


def push_fields(
    notification: Notification, item: InvitationItemOut, overlap: str | None,
) -> dict[str, Any]:
    """The keys an invitation's push carries beside every alert's: what it
    is, who it is from, the event and its time as the invitations list
    writes them. `overlap` is absent when nothing overlaps, `object_id` and
    `recurrence_id` when the invitation reached no calendar."""
    listed = item.model_dump(mode="json", include={"start", "end"})
    fields: dict[str, Any] = {
        "invitation": notification,
        "organizer": organizer_name(item),
        "summary": item.summary,
    }
    if overlap is not None:
        fields["overlap"] = overlap
    if item.object_id is not None:
        fields["object_id"] = str(item.object_id)
        fields["recurrence_id"] = item.recurrence_id
    fields["start"] = listed["start"]
    fields["end"] = listed["end"]
    fields["all_day"] = item.all_day
    return fields


# ---------------------------------------------------------------- the database side


def _msg_key_of(mail_alert: Alert) -> bytes:
    """The mail's msg_key, which its mail alert's dedupe_key carries."""
    return bytes.fromhex(mail_alert.dedupe_key.removeprefix(f"mail:{mail_alert.account_id}:"))


async def _overlap(scope: Scope, notification: Notification, item: InvitationItemOut) -> str | None:
    """The title of the first event the invitation overlaps; None for a
    cancellation or when nothing does."""
    from mail_verdict.api.calendar_events import OverlapSpan, find_overlaps

    if notification == "cancellation":
        return None
    [found] = await find_overlaps(scope, [OverlapSpan(
        start=item.start, end=item.end, all_day=item.all_day,
        object_id=item.object_id, uid=item.uid,
    )])
    return found[0].summary if found else None


async def raise_for_mail_alert(
    db: DatabaseConnection, mail_alert: Alert, now: datetime | None = None,
) -> Raised | None:
    """
    The invitation alert a just-delivered mail alert raises, written and
    ready to deliver -- None when its mail notifies as mail (module
    docstring).

    Args:
        db: Database connection
        mail_alert: The mail alert, delivered
        now: The current time, which decides whether the words carry a year

    Returns:
        The row, its push's keys and the older alerts it replaced; None when
        nothing was raised (nor ever is, for this mail)
    """
    from mail_verdict.api.invitations import open_invitations

    if (
        mail_alert.kind != "mail" or mail_alert.user_id is None
        or mail_alert.account_id is None
    ):
        return None
    if not await PushSubscriptionRepository(db).takes_invitations(mail_alert.user_id):
        return None
    msg_key = _msg_key_of(mail_alert)
    intake = await CalendarIntakeRepository(db).get_by_account_msg_key(
        mail_alert.account_id, msg_key,
    )
    if intake is None:
        return None
    notification = notification_for(intake.status, intake.method)
    if notification is None:
        return None

    scope = await Scope.for_user(db, mail_alert.user_id)
    item = item_of_mail(intake, waiting_items(await open_invitations(scope, with_overlaps=False)))
    if item is None:
        return None
    overlap = await _overlap(scope, notification, item)
    zone = await person_zone(db, mail_alert.user_id)
    title, body = fallback_text(notification, item, overlap, zone, now or datetime.now(UTC))
    alert = await AlertRepository(db).create_invitation_alert(
        mail_alert=mail_alert, msg_key=msg_key, title=title, body=body,
        object_id=item.object_id,
        recurrence_id=item.recurrence_id if item.object_id is not None else None,
    )
    if alert is None:
        return None
    superseded = (
        await _dismiss_older(db, alert) if alert.object_id is not None else []
    )
    return Raised(
        alert=alert, content=PushContent(fields=push_fields(notification, item, overlap)),
        superseded=superseded,
    )


async def _dismiss_older(db: DatabaseConnection, alert: Alert) -> list[uuid.UUID]:
    """Dismiss the person's other open invitation alerts about the same
    event: the one just raised is the newest."""
    async with db.session() as session:
        return list((
            await session.execute(
                update(Alert)
                .where(
                    Alert.kind == KIND, Alert.user_id == alert.user_id,
                    Alert.object_id == alert.object_id, Alert.id != alert.id,
                    Alert.dismissed_at.is_(None),
                )
                .values(dismissed_at=func.now())
                .returning(Alert.id)
            )
        ).scalars().all())


async def settle_user(
    db: DatabaseConnection, user_id: uuid.UUID, *, event_ring: EventRing | None = None,
) -> list[uuid.UUID]:
    """
    Dismiss the person's invitation alerts that no longer wait, or that a
    newer one about the same event replaced, and announce it: other
    devices withdraw the banner (the ids ride in later pushes' `resolved`,
    and the silent wake makes the phones look).

    Args:
        db: Database connection
        user_id: The person
        event_ring: Where open pages hear of dismissals; None skips them

    Returns:
        The ids of the alerts dismissed
    """
    from mail_verdict.api.invitations import open_invitations

    async with db.session() as session:
        rows = (
            await session.execute(
                select(
                    Alert.id, Alert.object_id, Alert.created_at, Alert.account_id,
                    Alert.dedupe_key,
                )
                .where(Alert.kind == KIND, Alert.user_id == user_id, Alert.dismissed_at.is_(None))
            )
        ).all()
    if not rows:
        return []
    intakes = CalendarIntakeRepository(db)
    open_alerts = [
        OpenAlert(
            id=row.id, object_id=row.object_id, created_at=row.created_at,
            intake=await intakes.get_by_account_msg_key(
                row.account_id,
                bytes.fromhex(
                    row.dedupe_key.removeprefix(f"{INVITATION_DEDUPE_PREFIX}{row.account_id}:")
                ),
            ),
        )
        for row in rows
    ]
    scope = await Scope.for_user(db, user_id)
    waiting = waiting_items(await open_invitations(scope, with_overlaps=False))
    gone = settled(open_alerts, waiting)
    if not gone:
        return []
    async with db.session() as session:
        dismissed = list((
            await session.execute(
                update(Alert)
                .where(Alert.id.in_(gone), Alert.dismissed_at.is_(None))
                .values(dismissed_at=func.now())
                .returning(Alert.id)
            )
        ).scalars().all())
    if dismissed:
        await announce_alerts_dismissed(db, event_ring, dismissed)
        logger.info(
            "Invitation alerts settled",
            extra={"user_id": str(user_id), "dismissed": len(dismissed)},
        )
    return dismissed


async def people_with_open_alerts(db: DatabaseConnection) -> set[uuid.UUID]:
    """Everyone with an invitation alert nobody has dismissed yet."""
    async with db.session() as session:
        return {
            user_id for user_id in (
                await session.execute(
                    select(Alert.user_id)
                    .where(Alert.kind == KIND, Alert.dismissed_at.is_(None))
                    .distinct()
                )
            ).scalars().all()
            if user_id is not None
        }

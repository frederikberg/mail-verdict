"""
Turning an emailed calendar invitation into a calendar entry.

An emailed REQUEST or CANCEL naming a UID already held never applies
automatically, whoever it claims to be from: the UID and the ORGANIZER
address that would authenticate it are both lines in the same `.ics` a
co-attendee already holds, so matching one against the other only
raises the price of forging a change, it does not stop one. Rather than
authenticate the sender, nothing here is silent instead -- every such
message becomes a `pending_review` row a person confirms by hand, and
the confirmation UI (api/invitations.py's own docstring) is the actual
defence: it shows what the message claims next to where it actually
came from. A REQUEST naming a UID nothing holds is a genuinely new
invitation and keeps importing on its own -- the worst it can do is
calendar spam, same as any other unsolicited mail. A REPLY keeps
applying automatically too, gated on the replying ATTENDEE actually
being the message's own sender: the harm a forged one can do is a wrong
attendance mark, not a moved or cancelled meeting.

A listener like spam/feedback.py, not a pipeline stage: it reacts to
`message`/`insert` with `origin = "sync"`, the same event
pipeline/enqueue.py's enqueue_live_arrival reacts to, and for the same
reason backfilled mail never reaches it -- the contract's backfill
suppression means no per-row `message` event fires at all while a
folder's first sync is in progress, so an insert this listener ever sees
is live mail by construction, with no separate watermark needed.

CalendarIntakeHandler.decide() is a pure read: given a message and its
parsed invitation, it works out what *would* happen -- which calendar,
which existing object, which calendar_intake status -- without writing
anything. handle_message_event() is the only caller that turns a
decision into a write, and it does so gated by CalendarIntakeRepository's
own uniqueness on (account_id, msg_key): the calendar_intake row is
always written first, so a redelivered or resynced message finds the row
already there and applies nothing a second time -- unless that row is
still "pending", meaning an earlier attempt wrote the gate but never
reached the object write it describes, in which case _apply() is given
another chance rather than the message being silently unprocessable
forever. api/invitations.py's
GET reuses decide() for a message that never went through this listener
(backfilled mail, or a message that arrived before intake was wired up)
to render the same "here is what this invitation is" view without ever
writing calendar_intake itself -- only the explicit
POST .../import an api/invitations.py endpoint performs writes there
for that case, matching the design's "backfilled mail is never imported
automatically" -- automatically is the operative word, a person choosing
"add to calendar" is not automatic.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import case, select
from sqlalchemy.dialects.postgresql import distinct_on

from mail_verdict.auth.scope import Scope
from mail_verdict.calendar import ical
from mail_verdict.database.models import Attachment, Identity, Message
from mail_verdict.postimap.actions import create_object, replace_object_data

if TYPE_CHECKING:
    from mail_verdict.calendar.repository import (
        CalendarIntakeRepository,
        CalendarPrefsRepository,
        CollectionRepository,
        DavAccountRepository,
        DavObjectRepository,
    )
    from mail_verdict.database.connection import DatabaseConnection
    from mail_verdict.database.models import CalendarIntake, DavObject
    from mail_verdict.postimap.listener import PostimapEvent

logger = logging.getLogger(__name__)

# Matches ui/src/components/mail/reading-pane.tsx's CALENDAR_CONTENT_TYPES
# -- the two content types a mail client's own reading pane treats a
# message as carrying an invitation for, kept as the one place both sides
# agree on rather than restated.
CALENDAR_CONTENT_TYPES = ("text/calendar", "application/ics")

# calendar_intake.method's CHECK constraint also allows COUNTER, for a
# future counter-proposal flow -- nothing here handles it yet, so a
# COUNTER message is left alone rather than guessed at.
_HANDLED_METHODS = frozenset({"REQUEST", "CANCEL", "REPLY"})

# decide() outcomes _apply() actually writes something for -- "updated"
# only for REPLY, since a REQUEST/CANCEL against an existing object
# never applies automatically (see decide()'s own comment on that). The
# intake row for either of these is inserted as "pending" first and
# promoted only once that write lands -- see _write_intake_row()'s
# docstring.
_WRITING_STATUSES = frozenset({"imported", "updated"})

# decide() outcomes that add to what waits for the person
# (api/invitations.py's open_invitations()).
_WAITING_STATUSES = frozenset({"imported", "pending_review", "unlinked"})


def invitation_ends_at(invitation: ical.ParsedInvitation) -> datetime | None:
    """
    When an invitation mail stops waiting by its own time: a REQUEST about
    one event or one occurrence, once that ends. A series waits for as long
    as it runs, and a cancellation by the time of the event it cancels, so
    neither has one.

    Args:
        invitation: The mail's parsed calendar attachment

    Returns:
        The end of what the mail proposes, or None
    """
    master = invitation.master
    if invitation.method != "REQUEST" or (master.is_recurring and master.recurrence_id is None):
        return None
    return master.dtend


@dataclass
class IntakeDecision:
    """What handle_message_event() would do with one invitation, and what
    api/invitations.py's GET renders for a message it has not (or not
    yet) been applied to. `existing` is the dav_objects row the UID
    already resolves to, when there is one -- present for update/cancel/
    reply/stale outcomes, absent for a fresh import or an unlinked one."""

    status: str
    reason: str | None = None
    dav_account_id: uuid.UUID | None = None
    collection_id: uuid.UUID | None = None
    existing: DavObject | None = None
    identity: Identity | None = None


class CalendarIntakeHandler:
    """Decides what an invitation email means, and -- only from
    handle_message_event() -- applies it."""

    def __init__(
        self,
        db: DatabaseConnection,
        intake_repo: CalendarIntakeRepository,
        object_repo: DavObjectRepository,
        prefs_repo: CalendarPrefsRepository,
        collection_repo: CollectionRepository,
        dav_account_repo: DavAccountRepository,
    ) -> None:
        self._db = db
        self._intake_repo = intake_repo
        self._object_repo = object_repo
        self._prefs_repo = prefs_repo
        self._collection_repo = collection_repo
        self._dav_account_repo = dav_account_repo

    # --- the listener entry point ---

    async def handle_message_event(self, event: PostimapEvent) -> None:
        """Only a live arrival is ever acted on -- see the module
        docstring for why that needs no separate backfill check."""
        if event.type != "message" or event.op != "insert" or event.origin != "sync":
            return
        try:
            message_id = uuid.UUID(event.id)
            account_id = uuid.UUID(event.account_id)
        except ValueError:
            logger.warning("Invalid ids in a message insert event")
            return
        await self.process_arrival(message_id, account_id)

    async def process_arrival(self, message_id: uuid.UUID, account_id: uuid.UUID) -> None:
        message = await self._load_message(message_id, account_id)
        if message is None:
            return
        data = await self.find_calendar_attachment(message_id)
        if data is None:
            return
        try:
            invitation = ical.parse_itip_message(data)
        except ValueError:
            return
        if invitation.method not in _HANDLED_METHODS:
            return

        decision = await self.decide(account_id, message, invitation)
        row, created = await self._write_intake_row(account_id, message, invitation, decision)
        if not created:
            # A redelivery of the same message finds a row already
            # sitting at the gate. "pending" means an earlier attempt
            # wrote the gate row but never got as far as applying it --
            # retryable, not a closed gate. Anything else is a genuine
            # terminal outcome already recorded; the never-classify-twice
            # gate does its job and this is a no-op.
            if row.status != "pending":
                return
            if decision.status not in _WRITING_STATUSES:
                # Decided anew, there is nothing left to write.
                existing = decision.existing
                await self._intake_repo.update_status(
                    row.id, status=decision.status, reason=decision.reason,
                    dav_account_id=decision.dav_account_id, collection_id=decision.collection_id,
                    object_id=existing.id if existing is not None else None,
                )
        await self._apply(row, decision, invitation, data)
        await self._announce(account_id, decision)

    async def _announce(self, account_id: uuid.UUID, decision: IntakeDecision) -> None:
        """Tell the mail account's owner their invitations count, when this
        mail added something that waits for them: a new event to answer, a
        change to confirm, an invitation in no calendar; and bring their
        reminders up to date for a change to confirm."""
        if decision.status not in _WAITING_STATUSES:
            return
        from mail_verdict.alerts.calendar_reminders import get_reminder_producer_if_ready
        from mail_verdict.api.invitations import announce_invitations

        scope = await Scope.for_account_owner(self._db, account_id)
        producer = get_reminder_producer_if_ready()
        if decision.status == "pending_review" and producer is not None and scope.user_id:
            # A held cancellation stops the event's reminders, a held change
            # changes their words (calendar/reminders.py).
            producer.note_user(scope.user_id)
        await announce_invitations(scope)

    # --- the pure decision, shared with a GET that never writes ---

    async def decide(
        self, account_id: uuid.UUID, message: Message, invitation: ical.ParsedInvitation,
    ) -> IntakeDecision:
        """What this invitation resolves to, right now -- no writes.

        Everything is resolved as the mail account's owner: only objects,
        calendars and DAV accounts that user owns are ever found, so an
        invitation can never reach into another user's calendar -- and an
        account nobody owns finds nothing at all."""
        scope = await Scope.for_account_owner(self._db, account_id)
        existing = await self._object_repo.find_by_uid_reachable(
            invitation.master.uid, account_id, scope,
        )

        if invitation.method == "CANCEL":
            if existing is None:
                return IntakeDecision(status="ignored")
            # Never applied automatically -- see the REQUEST branch's own
            # comment below for why. A person confirms a cancellation the
            # same way they confirm a move.
            return IntakeDecision(
                status="pending_review", dav_account_id=existing.account_id,
                collection_id=existing.collection_id, existing=existing,
                reason="an emailed cancellation needs confirming before it is applied",
            )

        if invitation.method == "REPLY":
            if existing is None:
                return IntakeDecision(status="ignored")
            if not self._reply_attendee_authorized(message, invitation):
                return IntakeDecision(
                    status="unauthorized", dav_account_id=existing.account_id,
                    collection_id=existing.collection_id, existing=existing,
                    reason="the sender does not match the attendee this reply is for",
                )
            held_in = await self._collection_repo.get_by_id(existing.collection_id)
            if held_in is not None and held_in.read_only:
                return IntakeDecision(
                    status="ignored", dav_account_id=existing.account_id,
                    collection_id=existing.collection_id, existing=existing,
                    reason="the event's calendar is read-only",
                )
            return IntakeDecision(
                status="updated", dav_account_id=existing.account_id,
                collection_id=existing.collection_id, existing=existing,
            )

        # REQUEST for a UID already held: never applied automatically,
        # however it is signed. Matching the incoming ORGANIZER against
        # the stored one only ever raises the price of forging one -- a
        # co-attendee of the real meeting already holds both the UID and
        # the ORGANIZER address, since they are lines in the same `.ics`
        # they themselves received, so ORGANIZER equality authenticates
        # nothing an attacker could not already produce. Rather than
        # authenticate the sender, nothing here is silent: the change
        # always becomes a row a person confirms, and the confirmation
        # UI is the actual defence -- it shows the address the message
        # came from next to the ORGANIZER it claims, and says plainly
        # what accepting would do.
        if existing is not None:
            if self._is_stale(existing, invitation):
                # An old SEQUENCE is very likely a resend or a replay
                # rather than something worth a person's attention --
                # this is the one case still auto-resolved, and it never
                # writes anything either.
                return IntakeDecision(
                    status="ignored_stale", dav_account_id=existing.account_id,
                    collection_id=existing.collection_id, existing=existing,
                )
            return IntakeDecision(
                status="pending_review", dav_account_id=existing.account_id,
                collection_id=existing.collection_id, existing=existing,
                reason="an emailed update needs confirming before it is applied",
            )

        identity = await self.resolve_attendee_identity(account_id, invitation)
        if identity is None:
            return IntakeDecision(status="unlinked", reason="no identity was among the attendees")

        collection_id = await self._prefs_repo.get_intake_collection_id(identity.id, scope)
        if collection_id is None:
            return IntakeDecision(
                status="unlinked", identity=identity,
                reason=f"{identity.email} has no intake calendar",
            )
        collection = await self._collection_repo.get_by_id(collection_id)
        if collection is None or collection.deleted_at is not None:
            return IntakeDecision(
                status="unlinked", reason="the intake calendar no longer exists", identity=identity,
            )
        if collection.read_only:
            # Manual import (api/invitations.py) already refuses a
            # read-only calendar with 400 -- automatic import silently
            # skipped this, so the write dead-lettered on the server and
            # (per the reverted-write fix above) said nothing about why.
            return IntakeDecision(
                status="unlinked", identity=identity,
                reason=f"{identity.email}'s intake calendar is read-only",
            )
        dav_account = await self._dav_account_repo.get_by_id(collection.account_id)
        if dav_account is None or not dav_account.is_active:
            return IntakeDecision(
                status="unlinked", identity=identity,
                reason="the calendar's DAV account is inactive",
            )
        if invitation.master.rrule is not None:
            try:
                ical.validate_rrule_frequency(invitation.master.rrule)
            except ValueError:
                # Quarantined rather than silently dropped: the message
                # still surfaces through api/invitations.py's GET, and a
                # person can choose to import it anyway -- which runs
                # into the identical check import_invitation() makes
                # before writing, so confirming it by hand cannot revive
                # what auto-import just refused.
                return IntakeDecision(
                    status="unlinked", identity=identity,
                    reason="its recurrence rule is too dense to expand safely",
                )
        return IntakeDecision(
            status="imported", dav_account_id=dav_account.id, collection_id=collection_id,
            identity=identity,
        )

    # --- applying a decision (listener only -- GET never calls this) ---

    async def _apply(
        self, row: CalendarIntake, decision: IntakeDecision,
        invitation: ical.ParsedInvitation, raw_data: str,
    ) -> None:
        if decision.status == "updated" and invitation.method == "REPLY":
            assert decision.existing is not None
            attendee = invitation.master.attendees[0] if invitation.master.attendees else None
            if attendee is None:
                # Unreachable given decide()'s own authorization check
                # above, which requires a matching attendee before ever
                # returning "updated" for a REPLY -- promoted directly
                # rather than left stuck at "pending" regardless.
                await self._intake_repo.update_status(
                    row.id, status="ignored", object_id=decision.existing.id,
                )
                return
            new_data = (
                ical.replace_exception_partstat_or_add(
                    decision.existing.data, attendee.email, attendee.partstat,
                    invitation.master.recurrence_id,
                )
                if invitation.master.recurrence_id is not None
                else ical.set_partstat(decision.existing.data, attendee.email, attendee.partstat)
            )
            async with self._db.session() as session:
                await replace_object_data(session, decision.existing.id, new_data)
                await self._intake_repo.update_status(
                    row.id, status="updated", object_id=decision.existing.id, session=session,
                )
            return

        if decision.status == "imported":
            assert decision.dav_account_id is not None and decision.collection_id is not None
            fixed = ical.set_schedule_agent_client_on_organizer(ical.strip_method(raw_data))
            async with self._db.session() as session:
                obj = await create_object(
                    session, dav_account_id=decision.dav_account_id,
                    collection_id=decision.collection_id, data=fixed,
                )
                await self._intake_repo.update_status(
                    row.id, status="imported", object_id=obj.id, session=session,
                )
            return

        # ignored / ignored_stale / unlinked / unauthorized / pending_review
        # -- the intake row already says everything there is to say;
        # nothing to write onto an object.

    # --- shared building blocks ---

    def _reply_attendee_authorized(
        self, message: Message, invitation: ical.ParsedInvitation,
    ) -> bool:
        """Whether this REPLY is entitled to write the PARTSTAT it
        carries: `_apply()` writes `attendees[0]`'s PARTSTAT onto the
        stored object without any other check, so a REPLY naming a UID
        the sender knows and an ATTENDEE of their own choosing could mark
        any other attendee's response -- accepted, declined, whatever the
        sender likes -- unless the attendee being updated is confirmed to
        be the message's own sender."""
        attendee = invitation.master.attendees[0] if invitation.master.attendees else None
        if attendee is None or not message.from_addr:
            return False
        return attendee.email.lower() == message.from_addr.lower()

    def _is_stale(self, existing: DavObject, invitation: ical.ParsedInvitation) -> bool:
        """SEQUENCE lower than the matching component's own stored
        SEQUENCE -- compared against the object's own resource, which is
        the source of truth for what has already been applied, not
        anything calendar_intake itself remembers."""
        try:
            master, exceptions = ical.parse_master_and_exceptions(existing.data)
        except ValueError:
            return False
        target = master
        if invitation.master.recurrence_id is not None:
            match = next(
                (e for e in exceptions if e.recurrence_id == invitation.master.recurrence_id), None,
            )
            if match is None:
                return False
            target = match
        return invitation.master.sequence < target.sequence

    async def resolve_attendee_identity(
        self, account_id: uuid.UUID, invitation: ical.ParsedInvitation,
    ) -> Identity | None:
        """The identity actually named in the ATTENDEE list -- never a
        to/cc fallback. decide()'s automatic import uses this and nothing
        else: a stranger who merely addresses you is not the same as
        being invited, and falling back to to/cc there is what let a
        spam invitation (or the RRULE bomb it carries) create a calendar
        entry for someone who was never an attendee. api/invitations.py's
        own_address is the same call: a forwarded invitation can still be
        imported by hand (POST .../import takes an explicit calendar_id
        and needs no identity resolution to know where), but is not
        something a reply can be sent for, which is exactly what
        own_address being null tells the UI."""
        async with self._db.session() as session:
            result = await session.execute(
                select(Identity).where(Identity.account_id == account_id)
            )
            identities = result.scalars().all()
        attendee_emails = {a.email.lower() for a in invitation.master.attendees}
        for identity in identities:
            if identity.email.lower() in attendee_emails:
                return identity
        return None

    async def find_calendar_attachment(self, message_id: uuid.UUID) -> str | None:
        """The best calendar attachment's body, decoded -- None if the
        message carries none, or if it carries one with no bytes fetched
        yet (a truncated message); find_calendar_attachments() for one."""
        return (await self.find_calendar_attachments([message_id])).get(message_id)

    async def find_calendar_attachments(
        self, message_ids: list[uuid.UUID],
    ) -> dict[uuid.UUID, str]:
        """
        Each message's best calendar attachment, decoded, in one query.

        A Google-shaped invitation carries both a bare text/calendar part
        and an application/ics one named invite.ics -- picked in
        CALENDAR_CONTENT_TYPES's own order (text/calendar first) rather
        than however Postgres happens to return an unordered `.first()`,
        which is not guaranteed stable across calls.

        Returns:
            message id -> the body; a message whose best attachment has no
            bytes fetched yet (a truncated message) or is not UTF-8 has no
            entry, as has one carrying none
        """
        if not message_ids:
            return {}
        priority = case(
            *[(Attachment.content_type == ct, i) for i, ct in enumerate(CALENDAR_CONTENT_TYPES)],
            else_=len(CALENDAR_CONTENT_TYPES),
        )
        async with self._db.session() as session:
            best = (
                await session.execute(
                    select(Attachment.message_id, Attachment.data)
                    .ext(distinct_on(Attachment.message_id))
                    .where(
                        Attachment.message_id.in_(message_ids),
                        Attachment.content_type.in_(CALENDAR_CONTENT_TYPES),
                    )
                    .order_by(Attachment.message_id, priority, Attachment.id)
                )
            ).all()
        bodies: dict[uuid.UUID, str] = {}
        for message_id, data in best:
            if data is None:
                continue
            try:
                bodies[message_id] = data.decode("utf-8")
            except UnicodeDecodeError:
                logger.warning("Calendar attachment on message %s is not UTF-8", message_id)
        return bodies

    async def _load_message(
        self, message_id: uuid.UUID, account_id: uuid.UUID,
    ) -> Message | None:
        async with self._db.session() as session:
            result = await session.execute(
                select(Message).where(
                    Message.id == message_id, Message.account_id == account_id,
                )
            )
            return result.scalar_one_or_none()

    async def _write_intake_row(
        self, account_id: uuid.UUID, message: Message,
        invitation: ical.ParsedInvitation, decision: IntakeDecision,
    ) -> tuple[CalendarIntake, bool]:
        """
        The never-classify-twice gate, written before _apply() writes
        anything -- but never with a terminal status _apply() has not
        actually reached yet. A decision _apply() will write something
        for (imported/updated/cancelled) is inserted as "pending" and
        promoted by _apply() itself once that write lands; anything
        interrupting between the two now leaves a row correctly saying
        "still in progress" rather than a terminal status with a NULL
        object_id that looked exactly like a completed import. A
        decision _apply() is a no-op for (ignored/ignored_stale/unlinked/
        unauthorized) has nothing left to promote, so it is written with
        its real status directly.
        """
        msg_key = message.msg_key
        initial_status = "pending" if decision.status in _WRITING_STATUSES else decision.status
        return await self._intake_repo.create_if_absent(
            account_id=account_id, msg_key=msg_key, ical_uid=invitation.master.uid,
            method=invitation.method, sequence=invitation.master.sequence,
            recurrence_id=invitation.master.recurrence_id,
            dav_account_id=decision.dav_account_id, collection_id=decision.collection_id,
            object_id=decision.existing.id if decision.existing is not None else None,
            status=initial_status, reason=decision.reason,
            ends_at=invitation_ends_at(invitation),
        )

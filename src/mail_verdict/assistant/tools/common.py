"""
What the domain tools (mail, calendar, contacts, orders, notes) share.

- `ToolRefusal`: a call a tool turns down, in words the model is told. A
  plan raises it (a changing tool has no other way to say "not this"); a run
  returns it as an error result. The loop treats it, and any other
  HTTPException a tool lets through, as a failed call.
- `refusing()`: turns what the endpoint functions raise (404, 403, a bad id,
  a failed validation) into a `ToolRefusal`. A thing that does not exist and
  a thing that belongs to someone else read the same, so a refusal says
  nothing about other people's data.
- Chip builders: a chip's words come from the object itself, never from a
  call's arguments.
- Small formatting helpers for the sentences plans and receipts carry.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import date, datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException
from pydantic import ValidationError

from mail_verdict.api.assistant_schemas import Chip, ReceiptIcon
from mail_verdict.assistant.tools.base import ReceiptDraft, ToolResult

# What the loop hands `run`: the plan's guard, or None when the call did not wait.
Guard = dict[str, Any] | None

NOT_FOUND = "That does not exist among this person's data."

# A confirmation shows at most this many things of one change.
MAX_CHIPS = 50
# One call may change at most this many things; more is several calls.
MAX_BATCH = 200
# What a tool hands the model of a long text before saying it was cut.
MAX_TEXT = 20000


class ToolRefusal(Exception):
    """A call a tool turns down. The message is plain words for the model
    and, through it, the person; it never holds data of anyone else's.

    Attributes:
        technical: The message is an endpoint's or a validator's own
            wording (`refusing()`), right for the model to correct its call
            but not for a receipt a person reads
    """

    def __init__(self, message: str, *, technical: bool = False) -> None:
        super().__init__(message)
        self.technical = technical


@contextmanager
def refusing() -> Iterator[None]:
    """Turn what the endpoint functions raise into a `ToolRefusal`."""
    try:
        yield
    except ToolRefusal:
        raise
    except HTTPException as exc:
        if exc.status_code in (403, 404):
            raise ToolRefusal(NOT_FOUND) from None
        raise ToolRefusal(str(exc.detail), technical=True) from None
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" if e["loc"] else e["msg"]
            for e in exc.errors()
        )
        raise ToolRefusal(problems, technical=True) from None
    except ValueError as exc:
        raise ToolRefusal(
            str(exc).splitlines()[0] if str(exc) else "Invalid value.", technical=True,
        ) from None


def parse_id(value: str, what: str = "id") -> uuid.UUID:
    """A UUID argument, or a refusal naming what was wrong."""
    try:
        return uuid.UUID(value.strip())
    except (ValueError, AttributeError):
        raise ToolRefusal(f"{what} must be an id as given by an earlier result.") from None


def parse_ids(values: Sequence[str], what: str = "id") -> list[uuid.UUID]:
    """Distinct UUID arguments in the order given, at most MAX_BATCH."""
    ids = list(dict.fromkeys(parse_id(v, what) for v in values))
    if not ids:
        raise ToolRefusal(f"Give at least one {what}.")
    if len(ids) > MAX_BATCH:
        raise ToolRefusal(f"At most {MAX_BATCH} at a time; split this into several calls.")
    return ids


def plural(count: int, one: str, many: str | None = None) -> str:
    """"1 mail", "3 mails"."""
    return f"{count} {one if count == 1 else many or one + 's'}"


def quoted(text: str | None, limit: int = 60) -> str:
    """A subject or title as it reads inside a sentence."""
    text = " ".join((text or "").split()) or "(no subject)"
    return f"“{text if len(text) <= limit else text[: limit - 1] + chr(8230)}”"


def clip(text: str | None, limit: int = MAX_TEXT) -> str:
    """A long text cut with a note, so the model knows it is not whole."""
    text = text or ""
    if len(text) <= limit:
        return text
    return f"{text[:limit]}\n[cut: {len(text) - limit} more characters]"


def as_json(value: Any) -> str:
    """What a reading tool tells the model."""
    return json.dumps(value, default=_json_default, ensure_ascii=False)


def _json_default(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return str(value)


def guarded(fn: Any) -> Any:
    """
    A reading tool's run from a function of (context, arguments): a refusal
    becomes the tool's error result, its words for the model and in plain
    words for the person.
    """

    async def run(ctx: Any, args: Any, guard: Guard) -> ToolResult:
        try:
            with refusing():
                return await fn(ctx, args)  # type: ignore[no-any-return]
        except ToolRefusal as exc:
            return failure(str(exc), error=plain_reason(exc))

    return run


def failure(message: str, *, error: str | None = None) -> ToolResult:
    """A run that could not do what was asked: `message` for the model,
    `error` for the person where it differs."""
    return ToolResult(content=message, is_error=True, error=error)


# Endpoint refusals a person can be told as they are, in their words.
_PLAIN_REFUSALS = {
    "This calendar is read-only": "This calendar is read-only.",
    "calendar has no identity": "This calendar has no sending address linked, so it cannot "
    "send invitations.",
    "dtend must be after dtstart": "The end has to be after the start.",
}
NOT_ACCEPTED = "It was not accepted as asked; the assistant was told why."


def plain_reason(exc: ToolRefusal) -> str:
    """Why a change failed, for the receipt a person reads: a tool's own
    refusal as it is, an endpoint's wording only where it reads plainly."""
    if exc.technical:
        return _PLAIN_REFUSALS.get(str(exc), NOT_ACCEPTED)
    if str(exc) == NOT_FOUND:
        return "It no longer exists."
    return str(exc)


def refused_change(sentence: str, icon: ReceiptIcon, exc: ToolRefusal) -> ToolResult:
    """A changing run that did nothing: the model is told the refusal as it
    came, the receipt says what did not happen and why in plain words."""
    return ToolResult(content=str(exc), is_error=True, receipts=[ReceiptDraft(
        sentence, icon, status="failed", error=plain_reason(exc),
    )])


def zone(name: str | None) -> ZoneInfo | timezone:
    """A zone by IANA name; UTC for none or an unknown one."""
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return timezone.utc


def when_text(
    start: datetime, end: datetime | None, all_day: bool, tz_name: str | None,
) -> str:
    """An event's time as a sentence reads it: "Thu 14 Dec, 14:00-15:00",
    "Sat 16 to Sun 17 Dec" for an all-day span. All-day ends are exclusive."""
    if all_day:
        first = start.date() if isinstance(start, datetime) else start
        last = (end.date() if end else first)
        if last > first:
            last = date.fromordinal(last.toordinal() - 1)
        if last <= first:
            return f"{first:%a %-d %b %Y}"
        return f"{first:%a %-d} to {last:%a %-d %b %Y}"
    tz = zone(tz_name)
    local = start.astimezone(tz)
    text = f"{local:%a %-d %b %Y, %H:%M}"
    if end is not None:
        local_end = end.astimezone(tz)
        if local_end.date() == local.date():
            text += f"-{local_end:%H:%M}"
        else:
            text += f" to {local_end:%a %-d %b, %H:%M}"
    return text


# --- Chips ------------------------------------------------------------------


def mail_chip(mail: Any) -> Chip:
    """A mail (live row, glacier row or projection), by what it says itself."""
    return Chip(
        kind="mail", id=str(mail.id), label=" ".join((mail.subject or "(no subject)").split()),
        detail=mail.from_addr, account_id=mail.account_id, folder_id=mail.folder_id,
        date=mail.received_at,
    )


def folder_chip(folder_id: uuid.UUID, account_id: uuid.UUID, name: str) -> Chip:
    """A folder."""
    return Chip(kind="folder", id=str(folder_id), label=name, account_id=account_id)


def event_chip(event: Any, color: str | None = None, calendar_name: str | None = None) -> Chip:
    """An event instance (`EventInstanceOut`)."""
    return Chip(
        kind="event", id=str(event.object_id), label=event.summary or "(no title)",
        detail=calendar_name, collection_id=event.calendar_id, recurrence_id=event.recurrence_id,
        starts_at=event.dtstart, ends_at=event.dtend, all_day=event.all_day, color=color,
    )


def contact_chip(contact: Any) -> Chip:
    """A contact (`ContactResponse`)."""
    return Chip(
        kind="contact", id=str(contact.id), label=contact.summary or "(no name)",
        collection_id=contact.addressbook_id,
        address=contact.emails[0].email if contact.emails else None,
    )


def order_chip(order: Any) -> Chip:
    """An order or ticket (`OrderListItem`)."""
    return Chip(
        kind="order", id=str(order.id), label=order.title or order.subject,
        detail=order.merchant or None, date=order.last_activity_at,
    )


def capped(chips: list[Chip]) -> list[Chip]:
    """The first MAX_CHIPS of a longer list."""
    return chips[:MAX_CHIPS]

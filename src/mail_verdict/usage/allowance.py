"""
A user's monthly allowance for the assistant.

What a month of a user's chats has used is read off their llm_usage rows of
purpose `assistant.chat` (setup chats record `assistant.setup` and are not
counted), within the calendar month in UTC. One unit is one token, with a
token read from the provider's prompt cache counted at a tenth, the share
it is billed at: `input - cache_read + cache_read / 10 + output`.

The limit is the user's own `users.assistant_monthly_allowance_tokens`, or
`assistant.default_monthly_allowance_tokens` where that is NULL; 0 is no
limit. A user who stored their own Anthropic key (assistant/own_key.py) has
no limit while it is stored and the assistant runs on Anthropic. It is
checked when a message is taken, never during a run.

Beside the tokens, the month's use is priced in euros (usage/cost.py) for
display only.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import ColumnElement, func, select

from mail_verdict.database.models import LlmUsage, User
from mail_verdict.settings.service import get_settings_service
from mail_verdict.usage.cost import cost_eur
from mail_verdict.usage.recorder import ASSISTANT_CHAT_PURPOSE

if TYPE_CHECKING:
    from mail_verdict.database.connection import DatabaseConnection


def month_bounds(now: datetime) -> tuple[datetime, datetime]:
    """The start of `now`'s calendar month in UTC and the start of the next."""
    now = now.astimezone(UTC)
    start = datetime(now.year, now.month, 1, tzinfo=UTC)
    end = datetime(now.year + (now.month == 12), now.month % 12 + 1, 1, tzinfo=UTC)
    return start, end


def _units() -> ColumnElement[Any]:
    """The SQL expression of one row's allowance units."""
    return (
        LlmUsage.input_tokens - LlmUsage.cache_read_tokens
        + LlmUsage.cache_read_tokens / 10 + LlmUsage.output_tokens
    )


async def used_tokens(
    db: DatabaseConnection, user_ids: list[uuid.UUID], start: datetime, end: datetime,
) -> dict[uuid.UUID, int]:
    """
    What each user's chats used in [start, end).

    Args:
        db: Database connection
        user_ids: The users to count; one missing from the result used nothing
        start: First instant counted
        end: First instant not counted
    """
    if not user_ids:
        return {}
    async with db.session() as session:
        rows = (await session.execute(
            select(LlmUsage.user_id, func.coalesce(func.sum(_units()), 0))
            .where(
                LlmUsage.user_id.in_(user_ids),
                LlmUsage.purpose == ASSISTANT_CHAT_PURPOSE,
                LlmUsage.created_at >= start,
                LlmUsage.created_at < end,
            )
            .group_by(LlmUsage.user_id)
        )).all()
    return {user_id: int(total) for user_id, total in rows if user_id is not None}


def effective_allowance(own: int | None) -> int:
    """The tokens a month a user may spend, 0 for no limit, given their own
    allowance column."""
    if own is not None:
        return own
    return int(get_settings_service().get("assistant")["default_monthly_allowance_tokens"])


@dataclass(frozen=True)
class Allowance:
    """Where a user stands this month.

    Attributes:
        limit: Tokens allowed, 0 for no limit
        used: Tokens used so far
        resets_at: When the month turns
        used_eur: What the counted use cost, None where a model it used has
            no price
        own_key: The user's own key pays for their chats, so there is no
            limit: one is stored and the assistant's provider uses it
    """

    limit: int
    used: int
    resets_at: datetime
    used_eur: float | None
    own_key: bool

    @property
    def limited(self) -> bool:
        """Whether there is a limit at all."""
        return self.limit > 0

    @property
    def used_fraction(self) -> float:
        """How much of the limit is used, 0 where there is none, capped at 1."""
        return min(1.0, self.used / self.limit) if self.limited else 0.0

    @property
    def exhausted(self) -> bool:
        """Whether the month's allowance is used up."""
        return self.limited and self.used >= self.limit


async def allowance_for(
    db: DatabaseConnection, user_id: uuid.UUID, now: datetime | None = None,
) -> Allowance:
    """
    Where a user stands this month.

    Args:
        db: Database connection
        user_id: The user
        now: The instant to judge the month by; the current time if None
    """
    start, end = month_bounds(now or datetime.now(UTC))
    async with db.session() as session:
        row = (await session.execute(
            select(
                User.assistant_monthly_allowance_tokens,
                User.assistant_api_key_encrypted.is_not(None),
            ).where(User.id == user_id)
        )).one_or_none()
    from mail_verdict.assistant.own_key import applies

    provider = str(get_settings_service().get_for_user("assistant", user_id)["provider"])
    own, own_key = (row[0], bool(row[1]) and applies(provider)) if row is not None else (
        None, False)
    used = (await used_tokens(db, [user_id], start, end)).get(user_id, 0)
    cost = await cost_eur(db, [user_id], [ASSISTANT_CHAT_PURPOSE], start, end)
    return Allowance(
        limit=0 if own_key else effective_allowance(own), used=used, resets_at=end,
        used_eur=cost.get(user_id, 0.0), own_key=own_key,
    )

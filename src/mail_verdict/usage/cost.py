"""
What model calls cost, in euros, from their llm_usage token counts.

The prices are config (`model_prices` in config.yaml): US dollars per
million tokens for each model, by the name a response reports (a dated
snapshot name, `gpt-x-2026-01-31`, takes the price of the name without its
date), apart for
uncached input, cache reads, cache writes and output, and one exchange rate
to euros. They are for showing what the assistant cost; nothing is limited
by them.

A model with no price makes the whole sum unknown (None) rather than
leaving its tokens out, so a new model never shows as free. Searches the
provider bills per search are not in llm_usage and not in the sum.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import func, select

from mail_verdict.config.loader import ModelPrice, get_config
from mail_verdict.database.models import LlmUsage

if TYPE_CHECKING:
    from mail_verdict.database.connection import DatabaseConnection


# The date a provider appends to name one snapshot of a model.
_SNAPSHOT_DATE = re.compile(r"-(?:\d{4}-\d{2}-\d{2}|\d{8})$")


def price_for(model: str, prices: dict[str, ModelPrice]) -> ModelPrice | None:
    """The price of the model a response reported: its own entry, else the
    entry of the same name without a trailing snapshot date. A variant
    (`-mini`) is a different model and never takes its parent's price."""
    return prices.get(model) or prices.get(_SNAPSHOT_DATE.sub("", model))


async def cost_eur(
    db: DatabaseConnection, user_ids: list[uuid.UUID], purposes: list[str],
    start: datetime, end: datetime,
) -> dict[uuid.UUID, float | None]:
    """
    What each user's calls of these purposes cost in [start, end).

    Args:
        db: Database connection
        user_ids: The users to price; one missing from the result made no call
        purposes: The llm_usage purposes counted
        start: First instant counted
        end: First instant not counted

    Returns:
        Euros per user, None for a user whose calls include a model with no
        price
    """
    if not user_ids:
        return {}
    async with db.session() as session:
        rows = (await session.execute(
            select(
                LlmUsage.user_id, LlmUsage.model,
                func.sum(LlmUsage.input_tokens), func.sum(LlmUsage.cache_read_tokens),
                func.sum(LlmUsage.cache_write_tokens), func.sum(LlmUsage.output_tokens),
            )
            .where(
                LlmUsage.user_id.in_(user_ids),
                LlmUsage.purpose.in_(purposes),
                LlmUsage.created_at >= start,
                LlmUsage.created_at < end,
            )
            .group_by(LlmUsage.user_id, LlmUsage.model)
        )).all()
    config = get_config().model_prices
    out: dict[uuid.UUID, float | None] = {}
    for user_id, model, input_, cache_read, cache_write, output in rows:
        assert user_id is not None  # filtered on user_id above
        price = price_for(model, config.per_million_tokens_usd)
        so_far = out.get(user_id, 0.0)
        if price is None or so_far is None:
            out[user_id] = None
            continue
        usd = (
            (input_ - cache_read - cache_write) * price.input
            + cache_read * price.cache_read + cache_write * price.cache_write
            + output * price.output
        ) / 1_000_000
        out[user_id] = so_far + usd * config.usd_to_eur
    return out

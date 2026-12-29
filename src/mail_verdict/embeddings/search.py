"""
Semantic search: the messages whose vectors point most nearly where the
query's does, in two tiers.

Deliberately separate from the neighbour hints of the classify stage
(pipeline/neighbors.py) -- this is the user-facing feature the embedding layer
exists to justify, not a prompt input, so it applies none of a hint pool's
restrictions. A user searching their own mail wants their own sent copies
found too.

The nearest messages come from the person's search file (search/meaning.py),
which leaves out everything outside the search before it picks them. The file
holds vectors of one model; the text is embedded with that one.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Literal, NamedTuple
from uuid import UUID

from mail_verdict.database.projection import MessageDisplay
from mail_verdict.embeddings.vectors import pack
from mail_verdict.search.client import MailFilter, ask_about_mail
from mail_verdict.search.mail import load_shown

if TYPE_CHECKING:
    from mail_verdict.auth.scope import Scope
    from mail_verdict.database.connection import DatabaseConnection

_EPOCH = datetime.min.replace(tzinfo=timezone.utc)

# Tier cut-offs on a hit's position between the pool's background level
# (the median score: what an unrelated message scores for this query) and
# its anchor (the third-best score, so one outlier hit cannot squash
# everything else): 1.0 is the anchor, 0.0 the background. Raw cosine
# similarity is meaningless across queries -- the best hit of a real query
# lands anywhere from 0.42 to 0.79 depending on its language, length and
# the corpus -- so tiers are relative to the pool's own spread. Calibrated
# against real mailbox queries: typically 5-40 hits in each tier.
TIER1_MIN = 0.55
TIER2_MIN = 0.25

# The nearest messages looked at before tiering. The median is only a
# background level when the pool is large, and near-duplicate mail clusters
# (hundreds of identical alert subjects) fill a small pool with a single topic.
_CANDIDATE_POOL_SIZE = 400


Tier = Literal[1, 2]


def assign_tiers(scores: list[float]) -> list[Tier | None]:
    """
    The tier of each score within its pool: 1 (likely), 2 (less likely) or
    None (dropped). Input order is preserved; a pool of three or fewer, or
    one with no spread, is all tier 1 -- the search always shows something.
    """
    n = len(scores)
    if n <= 3:
        return [1] * n
    ranked = sorted(scores, reverse=True)
    anchor = ranked[2]
    background = ranked[n // 2]
    span = anchor - background
    if span <= 0:
        return [1] * n

    def tier(score: float) -> Tier | None:
        position = (score - background) / span
        if position >= TIER1_MIN:
            return 1
        if position >= TIER2_MIN:
            return 2
        return None

    return [tier(score) for score in scores]


@dataclass(frozen=True)
class SemanticSearchResult:
    """One hit: the message and the tier (1 or 2) it landed in."""

    message: MessageDisplay
    tier: Tier


class SemanticPage(NamedTuple):
    """All hits. `catching_up`: the search file does not hold every message or
    every vector yet, so some can be missing."""

    hits: list[SemanticSearchResult]
    catching_up: bool


async def semantic_search(
    db: DatabaseConnection, scope: Scope, narrowed: MailFilter | None = None, *,
    query_vector: list[float], model: str, k: int = _CANDIDATE_POOL_SIZE,
) -> SemanticPage:
    """
    Find the messages whose vector is closest to a query vector and sort them
    into tiers (see assign_tiers): likely hits first, then less likely ones,
    each tier newest first. Messages below the second tier are dropped, so a
    query always returns its best hits and never a wall of noise.

    A time window or folder narrows the pool itself, before the k-nearest cut
    and so before tiering: it is a real restriction on what can match at all,
    not a filter over an already-decided page.

    Args:
        db: Database connection
        scope: Whose mail
        narrowed: Which of it; all by default
        query_vector: The already-embedded query text
        model: The model it was embedded with
        k: Size of the nearest-neighbour pool the tiers are computed over

    Returns:
        Tier 1 hits then tier 2 hits, each newest first; a message without
        a date sorts last within its tier
    """
    narrowed = narrowed or MailFilter()
    found = await ask_about_mail(
        db, scope, "meaning", narrowed, model=model, limit=k,
        vector=base64.b64encode(pack(query_vector)).decode(),
    )
    if found.answer is None:
        return SemanticPage([], found.catching_up)
    pool = [(UUID(message_id), alike) for message_id, alike in found.answer["hits"]]
    tier_of = {
        message_id: tier
        for (message_id, _), tier in zip(pool, assign_tiers([a for _, a in pool]), strict=True)
        if tier is not None
    }
    async with db.session() as session:
        messages = await load_shown(session, scope, tier_of, narrowed)
    kept = [SemanticSearchResult(message, tier_of[message.id]) for message in messages]
    # Dateless messages stay in their tier but sort behind every dated one.
    kept.sort(key=lambda r: r.message.received_at or _EPOCH, reverse=True)
    kept.sort(key=lambda r: (r.tier, r.message.received_at is None))
    return SemanticPage(kept, found.catching_up or found.answer["vectors_pending"])

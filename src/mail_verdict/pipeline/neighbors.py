"""
NeighborService: nearest-neighbour lookup restricted to human-originated
labels, for the classify stage's own neighbour hints.

Mail is enormously repetitive -- the same sender, the same template, month
after month -- so the nearest neighbours of a new message are dominated by
near-identical past ones. If the classifier's own past verdicts were in
that pool, the first verdict for a sender would become permanent: get one
newsletter wrong and every future one sees a spam neighbour, agrees, and
becomes another spam neighbour, indistinguishable from the model actually
being right. So the pool here is exactly two kinds of evidence, both
produced by a person rather than by this application: an explicit user
correction (verdicts.source = 'user_feedback'), and the folder a message
currently sits in. Nothing sourced from source = 'ai' or 'rule' ever
enters it, in this module or any other -- that is the whole point.

Folder membership is asymmetric evidence, not a second kind of verdict:
a message in Junk was put there by someone, which is a strong spam
signal, but a message simply sitting in the inbox is weak evidence of
not-spam -- it may just not have been dealt with yet. Both directions are
handed to the model as separate, labelled facts (see
pipeline/stages/classify.py) rather than collapsed into one score here.

Deliberately does not implement a near-duplicate short-circuit: a
sufficiently close neighbour is still only ever a hint in the prompt,
never a reason to skip the model call.

A model that is not shown what the person ruled can put wanted mail into
Junk, while spam that waits in the inbox for a moment harms nobody. So a
message whose neighbours cannot be read yet -- the person's search file is
behind right after their keys arrived, is being made again, or no search
process answers -- is put off, at no cost to its attempts (`_put_off`).
"""

from __future__ import annotations

import base64
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import exists, select, text

from mail_verdict.auth.scope import Scope
from mail_verdict.core.folder_roles import EFFECTIVE_ROLE_SQL
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.envelope import Envelope
from mail_verdict.database.models import Message, MessageEmbedding
from mail_verdict.pipeline.contracts import StageThrottled
from mail_verdict.processes.search import SearchUnavailable
from mail_verdict.seal.types import opened
from mail_verdict.search.client import MailFilter, ask_about_mail

logger = logging.getLogger(__name__)

# How many candidates to pull by raw similarity before label-based
# filtering narrows them down to at most `k` -- generous enough that a
# handful of unlabelled near-duplicates (no folder signal, no user
# correction) does not starve the result of hints entirely.
_CANDIDATE_POOL_MULTIPLIER = 6

_LOOK_AGAIN = timedelta(seconds=15)
# How long mail is put off: for a file that is behind, which holds the newest
# mail first, and for one that cannot be read at all.
_WHILE_BEHIND_SECONDS = 600.0
_WHILE_UNREADABLE_SECONDS = 86_400.0
# Nobody asked for this long: what was waited for then is over.
_FORGOTTEN_SECONDS = 300.0

# Per account: since when its mail is being put off, and when that was last asked.
_putting_off: dict[uuid.UUID, tuple[float, float]] = {}


def _put_off(account_id: uuid.UUID, *, readable: bool, complete: bool) -> None:
    """
    Raises:
        StageThrottled: The neighbours of this account's mail are not all
            there yet, and it has not been waited for them long enough
    """
    if readable and complete:
        _putting_off.pop(account_id, None)
        return
    now = time.monotonic()
    since, asked = _putting_off.get(account_id, (now, now))
    if now - asked > _FORGOTTEN_SECONDS:
        since = now
    _putting_off[account_id] = since, now
    if now - since < (_WHILE_BEHIND_SECONDS if readable else _WHILE_UNREADABLE_SECONDS):
        raise StageThrottled("similar mail cannot be read yet", retry_after=_LOOK_AGAIN)
    logger.warning("Classifying without all similar mail", extra={"account_id": account_id})


@dataclass(frozen=True)
class NeighborHint:
    """One labelled past message, offered to the classifier as evidence
    -- never as a verdict to imitate."""

    similarity: float
    is_spam: bool
    label_source: str  # "user_correction" | "junk_folder" | "inbox_folder"
    from_addr: str
    subject: str


class NeighborService:
    """Semantic neighbours for one message, filtered to human labels and
    scoped to one account. The person's search file finds them; what they are
    labelled comes from the rows."""

    def __init__(self, db: DatabaseConnection, account_id: uuid.UUID) -> None:
        self._db = db
        self._account_id = account_id

    async def hints_for(
        self, *, msg_key: bytes, k: int, min_similarity: float,
    ) -> list[NeighborHint]:
        """
        The message's k nearest human-labelled neighbours, nearest first.

        Args:
            msg_key: The message being classified -- excluded from its
                own results
            k: Maximum hints to return
            min_similarity: Cosine similarity floor; a neighbour below it
                is dropped rather than padding the result with noise

        Returns:
            Up to k hints ordered by similarity, descending. Empty if the
            message has no embedding, or nothing in scope has a human label.

        Raises:
            StageThrottled: They cannot be read yet
        """
        if k <= 0 or not await self._is_embedded(msg_key):
            return []
        try:
            alike, readable, complete = await self._nearest(
                msg_key, k * _CANDIDATE_POOL_MULTIPLIER,
            )
        except SearchUnavailable:
            alike, readable, complete = {}, False, False
        _put_off(self._account_id, readable=readable, complete=complete)
        alike = {i: similarity for i, similarity in alike.items() if similarity >= min_similarity}
        if not alike:
            return []
        async with self._db.session() as session:
            rows = (await session.execute(
                opened(text(
                    f"""
                    SELECT m.id, m.envelope, {EFFECTIVE_ROLE_SQL} AS effective_special_use,
                           uf.is_spam AS user_feedback_is_spam
                    FROM messages m
                    JOIN folders f ON f.id = m.folder_id
                    LEFT JOIN folder_prefs fp ON fp.folder_id = f.id
                    LEFT JOIN LATERAL (
                        SELECT is_spam FROM verdicts v
                        WHERE v.account_id = :account_id AND v.msg_key = m.msg_key
                          AND v.source = 'user_feedback'
                        ORDER BY v.created_at DESC LIMIT 1
                    ) uf ON true
                    WHERE m.id = ANY(:ids) AND m.account_id = :account_id
                      AND m.msg_key <> :msg_key
                      AND m.expunged_at IS NULL AND f.deleted_at IS NULL
                      AND coalesce({EFFECTIVE_ROLE_SQL}, '') NOT IN ('sent', 'drafts')
                    """
                ), Message.envelope),
                {"account_id": self._account_id, "msg_key": msg_key, "ids": list(alike)},
            )).all()
        hints: list[NeighborHint] = []
        for row in sorted(rows, key=lambda row: alike[row.id], reverse=True):
            labelled = _label(
                user_feedback_is_spam=row.user_feedback_is_spam,
                effective_special_use=row.effective_special_use,
            )
            if labelled is None:
                continue
            is_spam, label_source = labelled
            envelope = Envelope.of(row.envelope)
            hints.append(NeighborHint(
                similarity=alike[row.id], is_spam=is_spam, label_source=label_source,
                from_addr=envelope.from_addr or "", subject=envelope.subject or "",
            ))
        return hints[:k]

    async def _is_embedded(self, msg_key: bytes) -> bool:
        """Whether there is a vector to look for neighbours with."""
        async with self._db.session() as session:
            return bool(await session.scalar(select(exists().where(
                MessageEmbedding.account_id == self._account_id,
                MessageEmbedding.msg_key == msg_key, MessageEmbedding.status == "done",
            ))))

    async def _nearest(
        self, msg_key: bytes, limit: int,
    ) -> tuple[dict[uuid.UUID, float], bool, bool]:
        """
        The messages nearest to this one, itself among them, compared with
        the vector in its row: it may not have reached the search file.

        Returns:
            Message id to similarity, whether there is a usable file, and
            whether it holds everything
        """
        scope = await Scope.for_account_owner(self._db, self._account_id)
        account = MailFilter(self._account_id)
        held = (await ask_about_mail(self._db, scope, "model", account)).answer
        if held is None or held["model"] is None:
            return {}, held is not None, False
        async with self._db.session() as session:
            vector = await session.scalar(
                select(MessageEmbedding.embedding).where(
                    MessageEmbedding.account_id == self._account_id,
                    MessageEmbedding.msg_key == msg_key, MessageEmbedding.status == "done",
                    MessageEmbedding.model == held["model"],
                )
            )
        if vector is None:
            # Embedded for the model this person's search is about to move to.
            return {}, True, True
        found, behind = await ask_about_mail(
            self._db, scope, "meaning", account, model=held["model"], limit=limit + 1,
            vector=base64.b64encode(vector).decode(),
        )
        if found is None:
            return {}, False, False
        return {uuid.UUID(i): similarity for i, similarity in found["hits"]}, True, not behind


def _label(
    *, user_feedback_is_spam: bool | None, effective_special_use: str | None,
) -> tuple[bool, str] | None:
    """A human label for one candidate, or None if it has none.

    A user correction always wins over folder placement, whichever
    folder the message happens to sit in right now -- it is the more
    direct evidence and may be why the message moved in the first place.
    """
    if user_feedback_is_spam is not None:
        return user_feedback_is_spam, "user_correction"
    if effective_special_use == "junk":
        return True, "junk_folder"
    if effective_special_use == "inbox":
        return False, "inbox_folder"
    return None


__all__ = ["NeighborHint", "NeighborService"]

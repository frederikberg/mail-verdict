"""
Pipeline definitions: an append-only revision history, never a row updated
in place.

Every user owns one document. A user's current definition is the highest
`revision` among their rows; the revision number itself is one serial
shared by all users, so a number identifies one row instance-wide and a
base_revision is only ever compared against the author's own latest. A
misconfigured stage edit is recoverable by inspection ("what did it look
like before this revision") without a separate audit table -- the
revisions themselves are the audit trail. Building and storing the very
first revision is also where an existing deployment's `settings.rules` and
`spam.*` settings become a pipeline definition; see
`build_migrated_definition`.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import Row, func, insert, select, text

from mail_verdict.database.models import PipelineRevision
from mail_verdict.pipeline.contracts import JsonValue, StageDefinition
from mail_verdict.pipeline.effect_codec import EffectConfigError, effect_to_dict, parse_effect

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from mail_verdict.database.connection import DatabaseConnection

logger = logging.getLogger(__name__)

# Guards the read-current-then-insert in append() below, taken together
# with a hash of the user id so two users append at once while one user's
# writers queue. Distinct from every other advisory-lock key in the process
# (queue/manager.py's reclaim timer at 761_034_221, embeddings/worker.py's
# backfill lock at 761_034_222, pipeline/enqueue.py's reconciliation timer
# at 761_034_331).
_APPEND_LOCK_KEY = 761_034_402

# Only mail.received rules migrate into a stage -- the pipeline is
# enqueued on arrival only (see pipeline/enqueue.py), so a rule keyed to
# a move or a delete trigger has nothing left to fire it, and reacting to
# a move belongs to the stateless feedback listener in spam/feedback.py,
# never to a stage that could loop on its own writes.
_MIGRATABLE_TRIGGER = "mail.received"

_ACTION_TO_EFFECT_KIND: dict[str, str] = {
    "move_to": "move", "trash": "trash", "move_to_spam": "move",
    "mark_as": "set_flags", "star": "set_flags", "unstar": "set_flags",
    "tag": "tag", "remove_tag": "tag", "notify": "notify",
}


@dataclass(frozen=True)
class PipelineDefinition:
    """One revision's parsed document."""

    revision: int
    enabled: bool
    stages: tuple[StageDefinition, ...]


class StaleRevisionError(Exception):
    """`append`'s `expected_base_revision` no longer matches -- the API's
    409. Carries both numbers so a caller can report them without a
    second read."""

    def __init__(self, expected: int, actual: int) -> None:
        super().__init__(f"base_revision {expected} is stale -- current revision is {actual}")
        self.expected = expected
        self.actual = actual


class PipelineRevisionRepository:
    """CRUD over `pipeline_revisions` -- append-only, one history per user,
    current = the user's highest revision."""

    def __init__(self, db: DatabaseConnection) -> None:
        self._db = db

    async def current(self, user_id: uuid.UUID) -> PipelineDefinition | None:
        """The user's most recent revision, or None if they have never had one."""
        async with self._db.session() as session:
            row = await _current_row(session, user_id)
        if row is None:
            return None
        return _parse_document(row.revision, row.document)

    async def get(self, user_id: uuid.UUID, revision: int) -> PipelineDefinition | None:
        """One of the user's revisions, or None if it does not exist or
        belongs to someone else -- the source a restore reads from."""
        async with self._db.session() as session:
            row = (await session.execute(
                select(PipelineRevision.revision, PipelineRevision.document).where(
                    PipelineRevision.revision == revision, PipelineRevision.user_id == user_id,
                )
            )).one_or_none()
        if row is None:
            return None
        return _parse_document(row.revision, row.document)

    async def append(
        self,
        user_id: uuid.UUID,
        document: dict[str, Any],
        *,
        note: str | None = None,
        expected_base_revision: int | None = None,
    ) -> int:
        """
        Append a new revision to the user's history, returning its
        revision number.

        Args:
            user_id: The document's owner
            document: `{"enabled": bool, "stages": [...]}`
            note: Free-text, shown in the revision history
            expected_base_revision: If given, the revision the caller's
                edit was computed against. Checked against the user's
                current revision and the insert performed in the same
                transaction, serialized by an advisory lock held for
                its duration -- reading the current revision in one
                session and appending in another (a caller checking
                separately, then calling this with no expectation) lets
                two writers who read the same base both pass and both
                append, with the later one silently winning and the
                other writer's edit lost. Postgres gives no way to lock
                an aggregate query directly, which is why this takes a
                lock rather than `SELECT ... FOR UPDATE`.

        Returns:
            The new revision number

        Raises:
            StaleRevisionError: `expected_base_revision` no longer
                matches the user's current revision
        """
        async with self._db.session() as session:
            await _lock_user_history(session, user_id)
            if expected_base_revision is not None:
                current_revision = await _latest_revision(session, user_id)
                if current_revision != expected_base_revision:
                    raise StaleRevisionError(expected_base_revision, current_revision)
            return await _insert_revision(session, user_id, document, note)

    async def ensure(
        self, user_id: uuid.UUID, document: dict[str, Any], *, note: str,
    ) -> PipelineDefinition:
        """
        The user's current definition, first writing `document` as their
        revision if they have none -- a user's first document comes from a
        template (pipeline/template.py), made once under the same lock
        append() takes so two requests arriving together write one.
        """
        async with self._db.session() as session:
            await _lock_user_history(session, user_id)
            row = await _current_row(session, user_id)
            if row is not None:
                return _parse_document(row.revision, row.document)
            revision = await _insert_revision(session, user_id, document, note)
        return _parse_document(revision, document)

    async def list_revisions(self, user_id: uuid.UUID) -> list[dict[str, Any]]:
        """The user's revisions, newest first -- the history the API surfaces."""
        async with self._db.session() as session:
            result = await session.execute(
                select(
                    PipelineRevision.revision, PipelineRevision.note, PipelineRevision.created_at,
                )
                .where(PipelineRevision.user_id == user_id)
                .order_by(PipelineRevision.revision.desc())
            )
            return [
                {"revision": row.revision, "note": row.note, "created_at": row.created_at}
                for row in result.all()
            ]

    async def summaries(self) -> list[dict[str, Any]]:
        """Every user's current revision number and when it was written: what
        the admin overview can say. The document is its user's alone."""
        async with self._db.session() as session:
            result = await session.execute(
                text(
                    "SELECT DISTINCT ON (user_id) user_id, revision, created_at "
                    "FROM pipeline_revisions ORDER BY user_id, revision DESC"
                )
            )
            return [
                {
                    "user_id": row.user_id, "revision": row.revision, "changed_at": row.created_at,
                }
                for row in result.all()
            ]


async def _lock_user_history(session: AsyncSession, user_id: uuid.UUID) -> None:
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:key, hashtext(CAST(:user AS text)))"),
        {"key": _APPEND_LOCK_KEY, "user": str(user_id)},
    )


async def _current_row(
    session: AsyncSession, user_id: uuid.UUID,
) -> Row[int, dict[str, Any]] | None:
    result = await session.execute(
        select(PipelineRevision.revision, PipelineRevision.document)
        .where(PipelineRevision.user_id == user_id)
        .order_by(PipelineRevision.revision.desc())
        .limit(1)
    )
    return result.one_or_none()


async def _latest_revision(session: AsyncSession, user_id: uuid.UUID) -> int:
    return await session.scalar(
        select(func.coalesce(func.max(PipelineRevision.revision), 0))
        .where(PipelineRevision.user_id == user_id)
    ) or 0


async def _insert_revision(
    session: AsyncSession, user_id: uuid.UUID, document: dict[str, Any], note: str | None,
) -> int:
    result = await session.execute(
        insert(PipelineRevision)
        .values(user_id=user_id, document=document, note=note)
        .returning(PipelineRevision.revision)
    )
    return int(result.scalar_one())


def _parse_document(revision: int, document: dict[str, Any]) -> PipelineDefinition:
    stages = tuple(
        StageDefinition(
            stage_id=s["stage_id"], type=s["type"], name=s.get("name", s["stage_id"]),
            config=s.get("config", {}), enabled=s.get("enabled", True),
            halt=s.get("halt", False),
            accounts=(
                tuple(uuid.UUID(a) for a in s["accounts"]) if s.get("accounts") else None
            ),
        )
        for s in document.get("stages", [])
    )
    return PipelineDefinition(
        revision=revision, enabled=document.get("enabled", True), stages=stages,
    )


def definition_to_document(definition: PipelineDefinition) -> dict[str, JsonValue]:
    """The inverse of `_parse_document` -- used when writing a new revision
    derived from the current one (e.g. a restore)."""
    return {
        "enabled": definition.enabled,
        "stages": [
            {
                "stage_id": s.stage_id, "type": s.type, "name": s.name,
                "config": dict(s.config), "enabled": s.enabled, "halt": s.halt,
                "accounts": [str(a) for a in s.accounts] if s.accounts else None,
            }
            for s in definition.stages
        ],
    }


# The orders stage's fixed definition -- see pipeline/stages/orders.py.
# Config is empty: the first filter's patterns live in settings.orders.filter
# (read fresh per run), not in stage config, because the catch-up endpoint
# reads the same patterns and does not go through the pipeline at all.
_ORDERS_STAGE: dict[str, Any] = {
    "stage_id": "orders", "type": "orders", "name": "Bundle orders and tickets",
    "config": {}, "enabled": True, "halt": False, "accounts": None,
}


def insert_orders_stage(stages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Insert the `orders` stage into a stage list, unless one is already
    there -- so calling this twice never adds a second one.

    Position: directly after the last stage whose `config.when` is
    `{"verdict_is": "spam"}` (the stage a spam verdict routes into Junk
    through, whatever it is named); if there is none, directly after the
    last `classify` stage; if there is neither, first. A stage placed
    after a `halt: true` filing stage would never see mail that stage
    already filed, which is why "directly after move-spam" rather than
    "last" -- every filing stage in a deployed pipeline commonly halts.

    Args:
        stages: The current stage list, each entry the same dict shape
            `PipelineRevisionRepository`'s document stores

    Returns:
        A new list with the stage inserted, or the same stages (as a new
        list) unchanged if one of type "orders" already exists
    """
    if any(s.get("type") == "orders" for s in stages):
        return list(stages)

    spam_positions = [
        i for i, s in enumerate(stages)
        if s.get("config", {}).get("when") == {"verdict_is": "spam"}
    ]
    if spam_positions:
        insert_at = spam_positions[-1] + 1
    else:
        classify_positions = [i for i, s in enumerate(stages) if s.get("type") == "classify"]
        insert_at = classify_positions[-1] + 1 if classify_positions else 0

    result = list(stages)
    result.insert(insert_at, dict(_ORDERS_STAGE))
    return result


def build_migrated_definition(
    *, raw_rules: list[dict[str, Any]], spam_settings: dict[str, Any],
) -> dict[str, Any]:
    """
    Build the first pipeline revision's document from an existing
    deployment's `settings.rules` and `spam.*` settings.

    Args:
        raw_rules: The "rules" settings category's "rules" list
        spam_settings: The "spam" settings category

    Returns:
        A document ready for `PipelineRevisionRepository.append`
    """
    stages: list[dict[str, Any]] = []

    classify_stage: dict[str, Any] = {
        "stage_id": "classify", "type": "classify", "name": "Classify spam",
        "config": {}, "enabled": bool(spam_settings.get("enabled", True)), "halt": False,
    }
    stages.append(classify_stage)

    for i, raw in enumerate(raw_rules):
        migrated = _migrate_rule(raw, index=i)
        if migrated is not None:
            stages.append(migrated)

    if bool(spam_settings.get("auto_move_to_junk", True)):
        effects: list[dict[str, Any]] = [{"move": {"special_use": "junk"}}]
        if bool(spam_settings.get("auto_mark_read", True)):
            effects.append({"set_flags": {"seen": True}})
        move_spam_stage: dict[str, Any] = {
            "stage_id": "move-spam", "type": "match", "name": "Move spam to junk",
            "config": {"when": {"verdict_is": "spam"}, "effects": effects},
            "enabled": True, "halt": False,
        }
        stages.append(move_spam_stage)

    stages = insert_orders_stage(stages)

    return {"enabled": True, "stages": stages}


def _migrate_rule(raw: dict[str, Any], *, index: int) -> dict[str, Any] | None:
    """
    Migrate one `settings.rules` entry to a `match` stage, or None if it
    cannot be expressed in the new pipeline (a trigger other than
    mail.received -- see `_MIGRATABLE_TRIGGER`).
    """
    trigger = raw.get("trigger", "")
    name = raw.get("name") or f"rule-{index}"
    if trigger != _MIGRATABLE_TRIGGER:
        logger.warning(
            "Rule not migrated -- trigger no longer exists in the pipeline",
            extra={"rule": name, "trigger": trigger},
        )
        return None

    conditions = raw.get("conditions", {})
    if isinstance(conditions, list):
        conditions = {"all": conditions} if len(conditions) != 1 else conditions[0]

    effects: list[dict[str, Any]] = []
    halt = False
    for action in raw.get("actions", []):
        if not isinstance(action, dict) or len(action) != 1:
            continue
        (kind, value), = action.items()
        if kind == "stop":
            halt = True
            break
        if kind in ("copy_to", "forward_to"):
            logger.warning(
                "Action not migrated -- never implemented in PostIMAP mode",
                extra={"rule": name, "action": kind},
            )
            continue
        effect = _migrate_action(kind, value)
        if effect is not None:
            try:
                parse_effect(effect)
            except EffectConfigError:
                logger.warning(
                    "Action did not migrate cleanly", extra={"rule": name, "action": kind},
                )
                continue
            effects.append(effect)

    return {
        "stage_id": f"rule-{index}-{name}"[:63], "type": "match", "name": name,
        "config": {"when": conditions, "effects": effects}, "enabled": True, "halt": halt,
    }


def _migrate_action(kind: str, value: Any) -> dict[str, Any] | None:
    """One old-rule action dict entry to one new effect dict, or None if
    the action type has no successor (see `_ACTION_TO_EFFECT_KIND`)."""
    if kind == "move_to":
        return {"move": {"folder_name": value}}
    if kind == "move_to_spam":
        return {"move": {"special_use": "junk"}}
    if kind == "trash":
        return {"trash": {}}
    if kind == "mark_as":
        return {"set_flags": {"seen": value == "read"}}
    if kind == "star":
        return {"set_flags": {"flagged": True}}
    if kind == "unstar":
        return {"set_flags": {"flagged": False}}
    if kind == "tag":
        return {"tag": {"add": [value]}}
    if kind == "remove_tag":
        return {"tag": {"remove": [value]}}
    if kind == "notify":
        text_value = value if isinstance(value, str) else str(value)
        return {"notify": {"text": text_value}}
    logger.warning("Unknown action type, not migrated", extra={"action": kind})
    return None


__all__ = [
    "PipelineDefinition",
    "PipelineRevisionRepository",
    "StaleRevisionError",
    "build_migrated_definition",
    "definition_to_document",
    "effect_to_dict",
    "insert_orders_stage",
]

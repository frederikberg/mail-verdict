"""
Applying a stage's declared effects.

Every effect maps to exactly one call in postimap/actions.py or one write
to a MailVerdict-owned table, and every one of those calls is guarded: the
rowcount is the only thing believed. A guard that fails does not raise --
the message was expunged or moved between the run reading the world and
applying its effect, which is an ordinary race, not a bug -- it produces
an AppliedEffect the runner records as "not applied" and folds into a
`skipped` run rather than a `done` one.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from sqlalchemy import delete, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from mail_verdict.database.models import (
    MailTag,
    PipelineRun,
    TagSource,
    Verdict,
    VerdictSource,
)
from mail_verdict.database.owner import owner_of
from mail_verdict.pipeline.contracts import (
    Effect,
    EnqueueOrder,
    Expunge,
    Keywords,
    Move,
    Notify,
    RecordVerdict,
    SetFlags,
    StageMisconfigured,
    Tag,
    Trash,
    Webhook,
)
from mail_verdict.pipeline.message_view import FolderView, MessageView
from mail_verdict.postimap.actions import (
    expunge_guarded,
    move_message_guarded,
    set_flags_guarded,
    set_keywords_delta_guarded,
)
from mail_verdict.queue.notify import WorkQueueNotifier

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from mail_verdict.api.event_ring import EventRing
    from mail_verdict.database.connection import DatabaseConnection
    from mail_verdict.pipeline.context import FolderResolver

logger = logging.getLogger(__name__)

# What takes a message out of its folder or changes its marks.
_FILING = (Move, Trash, Expunge, SetFlags)


@dataclass(frozen=True)
class AppliedEffect:
    """What actually happened when one effect was applied -- or would have
    happened, in a dry run."""

    effect: Effect
    applied: bool
    detail: str


async def apply_effects(
    db: DatabaseConnection,
    view: MessageView,
    effects: tuple[Effect, ...],
    *,
    apply: bool,
    folders: FolderResolver,
    event_ring: EventRing | None,
    stage_id: str,
    filed: bool = False,
    run_id: uuid.UUID | None = None,
) -> tuple[MessageView, list[AppliedEffect]]:
    """
    Apply every effect in order, projecting each applied change onto
    `view` so a later stage in the same run sees intended state.

    Args:
        db: Database connection
        view: The message as the run currently sees it
        effects: Effects a stage returned, applied in order
        apply: False in a dry-run sweep -- every effect is resolved and
            recorded as it would have applied, but nothing is written
        folders: Resolves Move's folder reference for this account
        event_ring: Where a Notify effect is emitted, or None to skip it
        stage_id: The stage that produced these effects, for Notify/logs
        filed: Somebody filed the message since it arrived: it is not moved,
            deleted or marked any more
        run_id: The run to tell of a folder the message is moved to, so that
            it does not take its own move for somebody's when it runs again

    Returns:
        (the projected view, one AppliedEffect per input effect)

    Raises:
        StageMisconfigured: a Move's folder reference does not resolve
    """
    applied: list[AppliedEffect] = []
    current = view

    for effect in effects:
        if filed and isinstance(effect, _FILING):
            applied.append(AppliedEffect(effect, False, "not applied: filed elsewhere meanwhile"))
            continue
        if isinstance(effect, Move):
            target_id = await folders.resolve(
                folder_name=effect.folder_name,
                special_use=effect.special_use,
                folder_id=effect.folder_id,
            )
            if target_id is None:
                raise StageMisconfigured(
                    f"stage {stage_id!r}: move target does not resolve "
                    f"(name={effect.folder_name!r}, special_use={effect.special_use!r}, "
                    f"id={effect.folder_id})",
                    stage_id=stage_id,
                )
            if target_id == current.folder.id:
                applied.append(AppliedEffect(effect, False, "already in target folder"))
                continue
            if not apply:
                applied.append(AppliedEffect(effect, True, f"would move to {target_id}"))
                current = current.with_folder(
                    FolderView(id=target_id, imap_name="(dry-run)", special_use=effect.special_use)
                )
                continue
            rowcount = await _run(
                db, _move, current.message_id, target_id,
                expected_folder_id=current.folder.id, run_id=run_id,
            )
            if rowcount:
                current = current.with_folder(
                    await _resolve_folder_view(db, target_id, effect.special_use)
                )
                applied.append(AppliedEffect(effect, True, f"moved to {target_id}"))
            else:
                applied.append(AppliedEffect(effect, False, "not applied: message gone"))

        elif isinstance(effect, Trash):
            trash_id = await folders.resolve(special_use="trash")
            if trash_id is None:
                raise StageMisconfigured(
                    f"stage {stage_id!r}: account has no trash folder", stage_id=stage_id,
                )
            if trash_id == current.folder.id:
                applied.append(AppliedEffect(effect, False, "already in trash"))
                continue
            if not apply:
                applied.append(AppliedEffect(effect, True, "would move to trash"))
                current = current.with_folder(
                    FolderView(id=trash_id, imap_name="(dry-run)", special_use="trash")
                )
                continue
            rowcount = await _run(
                db, _move, current.message_id, trash_id,
                expected_folder_id=current.folder.id, run_id=run_id,
            )
            if rowcount:
                current = current.with_folder(
                    FolderView(id=trash_id, imap_name=current.folder.imap_name, special_use="trash")
                )
                applied.append(AppliedEffect(effect, True, "moved to trash"))
            else:
                applied.append(AppliedEffect(effect, False, "not applied: message gone"))

        elif isinstance(effect, Expunge):
            if not apply:
                applied.append(AppliedEffect(effect, True, "would expunge"))
                continue
            rowcount = await _run(
                db, expunge_guarded, current.message_id, expected_folder_id=current.folder.id,
            )
            applied.append(AppliedEffect(
                effect, bool(rowcount), "expunged" if rowcount else "not applied: message gone",
            ))

        elif isinstance(effect, SetFlags):
            flags = {
                k: v for k, v in {
                    "is_seen": effect.seen, "is_flagged": effect.flagged,
                    "is_answered": effect.answered, "is_deleted": effect.deleted,
                }.items() if v is not None
            }
            if not flags:
                applied.append(AppliedEffect(effect, False, "no flags set"))
                continue
            if not apply:
                applied.append(AppliedEffect(effect, True, f"would set {flags}"))
                current = _project_flags(current, flags)
                continue
            rowcount = await _run(
                db, set_flags_guarded, current.message_id,
                expected_folder_id=current.folder.id, **flags,
            )
            if rowcount:
                current = _project_flags(current, flags)
                applied.append(AppliedEffect(effect, True, f"set {flags}"))
            else:
                applied.append(AppliedEffect(effect, False, "not applied: message gone"))

        elif isinstance(effect, Keywords):
            if not effect.add and not effect.remove:
                applied.append(AppliedEffect(effect, False, "no keyword change"))
                continue
            new_keywords = tuple(
                kw for kw in (*current.keywords, *effect.add) if kw not in effect.remove
            )
            if not apply:
                applied.append(AppliedEffect(effect, True, f"would set keywords to {new_keywords}"))
                current = current.with_keywords(new_keywords)
                continue
            rowcount = await _run(
                db, set_keywords_delta_guarded, current.message_id,
                add=list(effect.add), remove=list(effect.remove),
            )
            if rowcount:
                current = current.with_keywords(new_keywords)
                applied.append(AppliedEffect(effect, True, f"keywords now {new_keywords}"))
            else:
                applied.append(AppliedEffect(effect, False, "not applied: message gone"))

        elif isinstance(effect, Tag):
            if not apply:
                detail = f"would tag {effect.add}/{effect.remove}"
                applied.append(AppliedEffect(effect, True, detail))
                new_tags = tuple(t for t in (*current.tags, *effect.add) if t not in effect.remove)
                current = current.with_tags(new_tags)
                continue
            await _apply_tags(db, current, effect)
            new_tags = tuple(t for t in (*current.tags, *effect.add) if t not in effect.remove)
            tags_changed = new_tags != current.tags
            current = current.with_tags(new_tags)
            applied.append(AppliedEffect(effect, True, f"tags now {new_tags}"))
            # mail_tags is this application's own table, with no PostIMAP
            # trigger to announce a write to it -- unlike SetFlags/Keywords
            # just above, which write PostIMAP-owned columns and get
            # mail.updated for free. Reused rather than a tag-specific
            # event: the client's own handler for it already re-fetches
            # the message on any changed field.
            if tags_changed and event_ring is not None:
                await event_ring.add(
                    current.account_id, "mail.updated",
                    {
                        "id": str(current.message_id), "account_id": str(current.account_id),
                        "changed": ["tags"],
                    },
                )

        elif isinstance(effect, RecordVerdict):
            if not apply:
                applied.append(
                    AppliedEffect(effect, True, f"would record verdict is_spam={effect.is_spam}")
                )
                continue
            recorded = await _record_verdict(db, current, effect)
            applied.append(
                AppliedEffect(
                    effect, recorded,
                    "verdict recorded" if recorded else "already had a verdict for this key",
                )
            )
            if recorded and event_ring is not None:
                await event_ring.add(
                    current.account_id, "verdict.issued",
                    {
                        "message_id": str(current.message_id), "is_spam": effect.is_spam,
                        "source": "ai", "account_id": str(current.account_id),
                    },
                )

        elif isinstance(effect, Notify):
            if event_ring is not None and apply:
                await event_ring.add(
                    current.account_id, "pipeline.notify",
                    {"stage": stage_id, "mail_id": str(current.message_id), "text": effect.text},
                )
            applied.append(AppliedEffect(effect, True, effect.text))

        elif isinstance(effect, EnqueueOrder):
            if not apply:
                applied.append(AppliedEffect(effect, True, f"would queue: {effect.reason}"))
                continue
            inserted = await _enqueue_order_mail_job(db, current, effect)
            applied.append(
                AppliedEffect(
                    effect, inserted,
                    f"queued: {effect.reason}" if inserted else "already queued",
                )
            )

        elif isinstance(effect, Webhook):
            if not apply:
                applied.append(AppliedEffect(effect, True, f"would deliver to {effect.name}"))
                continue
            queued = await _enqueue_webhook_delivery(db, current, effect)
            applied.append(
                AppliedEffect(
                    effect, queued,
                    f"queued for {effect.name}" if queued else f"already queued for {effect.name}",
                )
            )

        else:  # pragma: no cover -- exhaustive over the Effect union above
            raise StageMisconfigured(
                f"stage {stage_id!r}: unknown effect {effect!r}", stage_id=stage_id,
            )

    return current, applied


def _project_flags(view: MessageView, flags: dict[str, bool]) -> MessageView:
    # MessageView tracks only is_seen/is_flagged; is_answered and
    # is_deleted have no field to project onto, so they are dropped here
    # -- the write itself still applies via set_flags_guarded regardless.
    changes = {k: v for k, v in flags.items() if k in ("is_seen", "is_flagged")}
    return view.with_flags(**changes) if changes else view


async def _move(
    session: AsyncSession, message_id: uuid.UUID, target_folder_id: uuid.UUID, *,
    expected_folder_id: uuid.UUID, run_id: uuid.UUID | None,
) -> int:
    """Move the message and have its run know, in one transaction."""
    rowcount = await move_message_guarded(
        session, message_id, target_folder_id, expected_folder_id=expected_folder_id,
    )
    if rowcount and run_id is not None:
        await session.execute(
            update(PipelineRun).where(PipelineRun.id == run_id)
            .values(folder_id=target_folder_id)
            .execution_options(synchronize_session=False)
        )
    return rowcount


async def _run(
    db: DatabaseConnection,
    func: Callable[..., Awaitable[int]],
    *args: object,
    **kwargs: object,
) -> int:
    async with db.session() as session:
        return await func(session, *args, **kwargs)


async def _resolve_folder_view(
    db: DatabaseConnection, folder_id: uuid.UUID, special_use_hint: str | None,
) -> FolderView:
    from mail_verdict.database.models import Folder

    async with db.session() as session:
        result = await session.execute(
            select(Folder.imap_name, Folder.special_use).where(Folder.id == folder_id)
        )
        row = result.one_or_none()
    if row is None:
        return FolderView(id=folder_id, imap_name="(unknown)", special_use=special_use_hint)
    return FolderView(id=folder_id, imap_name=row.imap_name, special_use=row.special_use)


async def _apply_tags(db: DatabaseConnection, view: MessageView, effect: Tag) -> None:
    async with db.session() as session:
        for tag_name in effect.add:
            stmt = (
                pg_insert(MailTag)
                .values(
                    user_id=owner_of(view.account_id), account_id=view.account_id,
                    mail_id=view.message_id, tag_name=tag_name, source=TagSource.SPAM,
                )
                .on_conflict_do_nothing(constraint="uq_mail_tag")
            )
            await session.execute(stmt)
        if effect.remove:
            await session.execute(
                delete(MailTag)
                .where(
                    MailTag.mail_id == view.message_id, MailTag.tag_name.in_(list(effect.remove)),
                )
                .execution_options(synchronize_session=False)
            )


async def _enqueue_order_mail_job(
    db: DatabaseConnection, view: MessageView, effect: EnqueueOrder,
) -> bool:
    """
    Insert the orders queue's mail job (orders/repository.py's
    enqueue_mail_job, the one place this insert is written -- shared with
    the thread follow-up hook, orders/intake.py).

    Returns:
        True only when a new row was inserted -- see orders/worker.py's
        module docstring for why a duplicate enqueue must never count as
        having (re)applied anything.
    """
    from mail_verdict.orders.repository import enqueue_mail_job

    async with db.session() as session:
        inserted = await enqueue_mail_job(
            session, account_id=view.account_id, msg_key=view.msg_key,
            message_id=view.message_id, origin="live", priority=0,
            filter_reason=effect.reason,
            next_attempt_at=view.received_at or datetime.now(timezone.utc),
        )
        if inserted:
            await WorkQueueNotifier.notify(session, "orders")
        return inserted


async def _enqueue_webhook_delivery(
    db: DatabaseConnection, view: MessageView, effect: Webhook,
) -> bool:
    """
    Insert the webhook queue's delivery row (webhooks/repository.py's
    enqueue_delivery, the one place this insert is written -- shared with
    the backfill).

    Returns:
        True only when a new row was inserted; a mail already queued,
        delivered or failed for this name is left exactly as it is.
    """
    from mail_verdict.webhooks.repository import enqueue_delivery

    async with db.session() as session:
        return await enqueue_delivery(
            session, effect, account_id=view.account_id, msg_key=view.msg_key,
            message_id=view.message_id, origin="live", priority=0,
        )


async def _record_verdict(db: DatabaseConnection, view: MessageView, effect: RecordVerdict) -> bool:
    """
    Insert a verdict under ON CONFLICT DO NOTHING against the partial
    unique index on (account_id, msg_key) WHERE source = 'ai' -- this is the
    never-classify-twice gate holding even against two runs racing on the same
    message, not just the history check a stage makes before deciding to
    classify at all.
    """
    async with db.session() as session:
        result = await session.execute(
            pg_insert(Verdict).values(
                user_id=owner_of(view.account_id),
                mail_id=view.message_id, account_id=view.account_id, msg_key=view.msg_key,
                from_addr=view.from_addr or None, is_spam=effect.is_spam,
                model_used=effect.model, reasoning=effect.reasoning, source=VerdictSource.AI,
            ).on_conflict_do_nothing(
                index_elements=["account_id", "msg_key"], index_where=text("source = 'ai'"),
            )
        )
        return bool(result.rowcount)  # type: ignore[attr-defined]

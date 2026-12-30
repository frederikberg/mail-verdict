"""
The pipeline runner: claims a `pipeline_runs` row, executes the current
pipeline definition against it, and leaves the row in a terminal status.

The three invariants the design rests on, each closing a family of races:

  - The run reads the world at execution time. The claimed row carries
    only (account_id, msg_key, message_id) -- everything else about the
    message is re-read from the database, so a message that moved or was
    expunged between enqueue and execution is simply seen as it is now.
  - Every effect is applied with a guard predicate and the rowcount is the
    truth (pipeline/effects.py) -- never assumed from having issued the
    UPDATE.
  - Effects are projected onto the in-memory MessageView as they apply, so
    a later stage in the same run sees intended state without a re-read.

A run can be hours or days late: its provider was away, or its person agreed to
one only now. A message somebody has filed in another folder since is judged as
any other, and stays where it is and as it is (`_filed_since`).

A crash mid-run re-executes from the first stage; every effect is
idempotent (see pipeline/contracts.py), so this is safe by construction
and there is no per-stage checkpoint to reconstruct.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Literal, cast

from sqlalchemy import Table, select, text

from mail_verdict.auth.ownership import owner_of_account
from mail_verdict.core.retry import RetryConfig
from mail_verdict.database.models import Message, PipelineRun, VerdictSource
from mail_verdict.orders.lookup import OrderLookup
from mail_verdict.pipeline import effect_codec
from mail_verdict.pipeline.context import (
    BoundLog,
    FolderResolver,
    ModelGateway,
    RunContext,
    VerdictView,
    current_verdict_for_mail,
    history_for_msg_key,
)
from mail_verdict.pipeline.contracts import (
    RecordVerdict,
    StageMisconfigured,
    StageNotAgreed,
    StageOutcome,
    StageThrottled,
    StageTransient,
    StageUnavailable,
)
from mail_verdict.pipeline.effects import AppliedEffect, apply_effects
from mail_verdict.pipeline.message_view import MessageView, load_message_view
from mail_verdict.pipeline.neighbors import NeighborService
from mail_verdict.pipeline.registry import build_stage
from mail_verdict.pipeline.revisions import PipelineRevisionRepository
from mail_verdict.pipeline.scope import folder_in_pipeline_scope
from mail_verdict.pipeline.template import current_or_template
from mail_verdict.queue.backoff import compute_backoff
from mail_verdict.queue.manager import QueueManager
from mail_verdict.queue.work_queue import WorkQueue
from mail_verdict.queue.worker_loop import default_worker_loop
from mail_verdict.seal.types import sealed_param

if TYPE_CHECKING:
    import asyncio

    from mail_verdict.api.event_ring import EventRing
    from mail_verdict.database.connection import DatabaseConnection
    from mail_verdict.database.repository import AccountPrefsRepository
    from mail_verdict.pipeline.contracts import Stage, StageDefinition
    from mail_verdict.queue.notify import WorkQueueNotifier
    from mail_verdict.settings.credentials import ProviderCredentialRepository
    from mail_verdict.settings.service import SettingsService

logger = logging.getLogger(__name__)

QUEUE_NAME = "pipeline"

_DEFAULT_UNAVAILABLE_DELAY_S = 60.0


@dataclass
class _RunResult:
    """What one run's execution produced, before it is written back."""

    status: str
    skip_reason: str | None
    trace: tuple[dict[str, Any], ...]
    model_calls: int
    pipeline_rev: int | None = None
    halted_at_stage: str | None = None
    # The spam check was left out: the person has not agreed to the provider.
    awaits_agreement: bool = False


class PipelineRunner:
    """Owns the `pipeline` queue's worker body: claim, execute, terminate."""

    def __init__(
        self,
        db: DatabaseConnection,
        settings_service: SettingsService,
        cred_repo: ProviderCredentialRepository,
        account_prefs_repo: AccountPrefsRepository,
        event_ring: EventRing | None,
        notifier: WorkQueueNotifier | None = None,
    ) -> None:
        self._db = db
        self._settings = settings_service
        self._cred_repo = cred_repo
        self._account_prefs_repo = account_prefs_repo
        self._event_ring = event_ring
        self._notifier = notifier
        self._revisions = PipelineRevisionRepository(db)
        self._table = cast(Table, PipelineRun.__table__)
        self._work_queue = WorkQueue(db, self._table)

    def register(self, manager: QueueManager) -> WorkQueue:
        """Register the `pipeline` queue with the shared QueueManager."""
        return manager.register(
            QUEUE_NAME, self._table, self._worker_body, circuit_name=self._circuit_name,
        )

    def _circuit_name(self) -> str:
        """The breaker a classify stage's calls actually trip.

        `ModelGateway` names its breaker for `(provider, category)`, the
        live `ai.provider` setting and the fixed category "ai" -- so this
        is resolved per call, not captured at registration.
        """
        return f"{str(self._settings.get('ai')['provider']).lower()}:ai"

    async def dry_run(
        self, *, account_id: uuid.UUID, message_id: uuid.UUID,
        origin: Literal["live", "historical"] = "live",
    ) -> _RunResult:
        """
        Execute the current pipeline definition of the message's owner
        against one message without applying anything or touching
        pipeline_runs -- the POST /api/pipeline/test endpoint.

        A synthetic row, never persisted: apply is forced False regardless
        of what a caller passes, since a dry run that could write would
        not be one. msg_key is left blank -- _load_view only falls back to
        it when message_id fails to resolve, and a blank key resolves to
        nothing rather than to some other message.

        Args:
            account_id: Account the message belongs to
            message_id: The message's current messages.id
            origin: 'live' or 'historical' -- which stages are eligible

        Returns:
            The same _RunResult a real run produces, trace included
        """
        row = {
            "id": uuid.uuid4(), "account_id": account_id, "message_id": message_id,
            "msg_key": b"", "origin": origin, "apply": False,
        }
        return await self._execute_run(row)

    async def dry_run_stage(
        self, *, account_id: uuid.UUID, message_id: uuid.UUID,
        stage_def: StageDefinition, origin: Literal["live", "historical"] = "live",
    ) -> dict[str, Any]:
        """
        Execute one stage definition -- not necessarily one already saved
        in a revision -- against one message, without applying anything.
        POST /api/pipeline/stages/{id}/test, and also what a client
        validates a not-yet-saved stage edit against before writing it.

        Unlike dry_run(), this never reads the current pipeline
        definition: the stage under test runs alone, seeing the same
        verdict/history/neighbours a real run would load, but no facts
        from any other stage (there are none, since nothing ran before
        it).

        Returns:
            One trace entry, in the same shape pipeline_runs.trace stores
        """
        view = await self._load_view(
            {"message_id": message_id, "account_id": account_id, "msg_key": b""},
        )
        if view is None:
            return {
                "stage_id": stage_def.stage_id, "type": stage_def.type, "matched": False,
                "detail": "skipped: message gone", "halt": False, "effects": [], "applied": [],
                "usage": None,
            }

        async with self._db.session() as session:
            owner = await owner_of_account(session, account_id)
        if owner is None:
            return {
                "stage_id": stage_def.stage_id, "type": stage_def.type, "matched": False,
                "detail": "skipped: account has no owner", "halt": False, "effects": [],
                "applied": [], "usage": None,
            }

        settings_snapshot = self._settings_for(owner)
        retry_config = RetryConfig.from_settings(settings_snapshot.get("retry", {}))
        account_prefs = await self._account_prefs_repo.get_by_account(account_id)

        ctx = RunContext(
            run_id=uuid.uuid4(), account_id=account_id, origin=origin, apply=False,
            settings=settings_snapshot, trace=(), facts={},
            verdict=await current_verdict_for_mail(self._db, view.message_id),
            history=await history_for_msg_key(
                self._db, account_id=account_id, msg_key=view.msg_key,
            ),
            folders=FolderResolver(self._db, account_id),
            neighbors=NeighborService(self._db, account_id),
            models=ModelGateway(self._db, self._cred_repo, retry_config, user_id=owner),
            log=BoundLog(logger, run_id="dry-run-stage"),
            account_spam_enabled=bool(account_prefs and account_prefs.spam_enabled),
            account_orders_enabled=bool(account_prefs and account_prefs.orders_enabled),
            orders=OrderLookup(self._db, owner),
        )

        stage = build_stage(stage_def)
        if origin not in type(stage).runs_on:
            return _trace_entry(stage_def, StageOutcome(
                matched=False, detail=f"skipped: does not run on {origin} mail",
            ))
        if stage_def.accounts is not None and account_id not in stage_def.accounts:
            return _trace_entry(
                stage_def, StageOutcome(matched=False, detail="skipped: out of account scope"),
            )

        outcome = await _execute(stage, view, ctx)
        _, applied = await apply_effects(
            self._db, view, outcome.effects, apply=False,
            folders=ctx.folders, event_ring=None, stage_id=stage_def.stage_id,
        )
        # Same combination _execute_run's own loop makes -- a stage tested
        # here alone should report the same halt value a real run would.
        outcome = replace(outcome, halt=(stage_def.halt and outcome.matched) or outcome.halt)
        return _trace_entry(stage_def, outcome, applied=applied)

    def _settings_for(self, user_id: uuid.UUID) -> dict[str, dict[str, Any]]:
        """Every category as the instance holds it, with the orders category
        as `user_id` sees it: their own filter patterns and language."""
        snapshot = self._settings.get_all()
        snapshot["orders"] = self._settings.get_for_user("orders", user_id)
        return snapshot

    def _pipeline_settings(self) -> dict[str, Any]:
        return self._settings.get("pipeline") if self._settings.has_category("pipeline") else {}

    async def _worker_body(self, worker_id: str, stop_event: asyncio.Event) -> None:
        settings = self._pipeline_settings()
        lease_seconds = float(settings.get("lease_seconds", 120))
        poll_interval = float(settings.get("poll_interval_seconds", 2.0))
        wake_event = self._notifier.event_for(QUEUE_NAME) if self._notifier else None

        max_attempts = int(settings.get("max_attempts", 5))
        await default_worker_loop(
            self._work_queue, worker_id=worker_id, stop_event=stop_event,
            batch_size=1, lease_seconds=lease_seconds,
            handle_item=self._handle_item, wake_event=wake_event, poll_interval=poll_interval,
            max_attempts=max_attempts,
        )

    async def _handle_item(self, row: Mapping[str, Any]) -> None:
        item_id = row["id"]
        worker_id = str(row["claimed_by"])
        settings = self._pipeline_settings()

        try:
            outcome = await self._execute_run(row)
        except StageMisconfigured as exc:
            await self._finish_failed(row, str(exc), exc.code, stage_id=exc.stage_id)
            return
        except StageUnavailable as exc:
            delay = float(settings.get("unavailable_probe_seconds", _DEFAULT_UNAVAILABLE_DELAY_S))
            await self._work_queue.release_untouched(item_id, worker_id=worker_id)
            await self._push_next_attempt(item_id, delay)
            logger.warning("Run suspended", extra={"run_id": item_id, "reason": exc.code})
            return
        except StageThrottled as exc:
            delay = (
                exc.retry_after.total_seconds() if exc.retry_after else _DEFAULT_UNAVAILABLE_DELAY_S
            )
            await self._work_queue.release_untouched(item_id, worker_id=worker_id)
            await self._push_next_attempt(item_id, delay)
            return
        except StageTransient as exc:
            await self._retry_transient(row, str(exc), exc.code)
            return
        except Exception as exc:  # noqa: BLE001 -- unknown failure, same retry-then-fail path
            await self._retry_transient(row, f"unexpected: {exc}", "internal")
            return

        await self._finish_ok(row, outcome)

    async def _execute_run(self, row: Mapping[str, Any]) -> _RunResult:
        """Execute the current pipeline definition of the claimed row's
        account owner against it. Raises a Stage* exception on any stage failure; the caller
        decides retry/suspend/fail from the exception type."""
        run_id = row["id"]
        account_id = row["account_id"]
        origin = row["origin"]
        apply_writes = bool(row["apply"])

        # The mail's owner's own document runs -- never anyone else's.
        async with self._db.session() as session:
            owner = await owner_of_account(session, account_id)
        if owner is None:
            return _RunResult(
                status="skipped", skip_reason="account_has_no_owner", trace=(), model_calls=0,
            )
        definition = await current_or_template(self._revisions, owner)
        if not definition.enabled:
            return _RunResult(
                status="skipped", skip_reason="pipeline_disabled", trace=(), model_calls=0,
            )

        view = await self._load_view(row)
        if view is None:
            return _RunResult(status="skipped", skip_reason="message_gone", trace=(), model_calls=0)
        # The enqueue-time gate's own predicate, re-checked because the
        # message may have moved out of scope between enqueue and execution.
        if view.is_draft or not folder_in_pipeline_scope(
            view.folder.special_use, view.folder.pipeline_enabled,
        ):
            return _RunResult(
                status="skipped", skip_reason="out_of_scope", trace=(), model_calls=0,
            )

        settings_snapshot = self._settings_for(owner)
        retry_config = RetryConfig.from_settings(settings_snapshot.get("retry", {}))
        account_prefs = await self._account_prefs_repo.get_by_account(account_id)

        ctx = RunContext(
            run_id=run_id, account_id=account_id, origin=origin, apply=apply_writes,
            settings=settings_snapshot, trace=(), facts={},
            verdict=await current_verdict_for_mail(self._db, view.message_id),
            history=await history_for_msg_key(
                self._db, account_id=account_id, msg_key=view.msg_key,
            ),
            folders=FolderResolver(self._db, account_id),
            neighbors=NeighborService(self._db, account_id),
            models=ModelGateway(self._db, self._cred_repo, retry_config, user_id=owner),
            log=BoundLog(logger, run_id=str(run_id)),
            account_spam_enabled=bool(account_prefs and account_prefs.spam_enabled),
            account_orders_enabled=bool(account_prefs and account_prefs.orders_enabled),
            orders=OrderLookup(self._db, owner),
            catching_up=bool(row.get("awaits_agreement")),
        )
        filed = _filed_since(row, view)
        earlier = {entry["stage_id"]: entry for entry in row.get("trace") or []}
        awaits_agreement = False

        trace: list[dict[str, Any]] = []
        model_calls = 0
        halted_at: str | None = None

        for stage_def in definition.stages:
            if not stage_def.enabled:
                continue
            stage = build_stage(stage_def)
            if origin not in type(stage).runs_on:
                trace.append(_trace_entry(stage_def, StageOutcome(
                    matched=False, detail=f"skipped: does not run on {origin} mail",
                )))
                continue
            if stage_def.accounts is not None and account_id not in stage_def.accounts:
                trace.append(_trace_entry(stage_def, StageOutcome(
                    matched=False, detail="skipped: out of account scope",
                )))
                continue

            outcome = await _execute(stage, view, ctx)
            awaits_agreement |= outcome.awaits_agreement
            if outcome.usage is not None:
                model_calls += 1

            view, applied = await apply_effects(
                self._db, view, outcome.effects, apply=apply_writes,
                folders=ctx.folders, event_ring=self._event_ring, stage_id=stage_def.stage_id,
                filed=filed, run_id=run_id,
            )
            # stage_def.halt is the persisted per-stage config a person sets
            # in the pipeline editor; outcome.halt is a stage halting on its
            # own initiative (nothing sets it today, but the field exists
            # for one that might). Combined once, here, so the trace this
            # run reports and the break decision this loop actually makes
            # can never disagree about which stage halted it.
            #
            # stage_def.halt only takes effect when the stage actually
            # matched: a match stage whose conditions did not fire is the
            # ordinary, cheap "did nothing" case, and a halt configured on
            # it must not end the run for every other message just because
            # this one didn't match -- the same reading a Sieve `stop` or
            # a Thunderbird "Stop execution" action already has, and the
            # one the legacy-rule migration assumes (pipeline/revisions.py
            # derives halt from the `stop` action, and an action only runs
            # when its rule matched).
            outcome = replace(outcome, halt=(stage_def.halt and outcome.matched) or outcome.halt)
            # What a rule did when the mail arrived stays on record.
            trace.append(
                earlier[stage_def.stage_id]
                if ctx.catching_up and not applied and stage_def.type != "classify"
                and stage_def.stage_id in earlier
                else _trace_entry(stage_def, outcome, applied=applied)
            )
            ctx = ctx.with_trace_entry(outcome)
            ctx = await self._with_new_verdict(ctx, view, outcome, applied)

            if outcome.halt:
                halted_at = stage_def.stage_id
                break

        return _RunResult(
            status="done", skip_reason=None, trace=tuple(trace),
            model_calls=model_calls, pipeline_rev=definition.revision, halted_at_stage=halted_at,
            awaits_agreement=awaits_agreement,
        )

    async def _with_new_verdict(
        self, ctx: RunContext, view: MessageView, outcome: StageOutcome,
        applied: list[AppliedEffect],
    ) -> RunContext:
        """
        The context a later stage in the same run (move-spam, most notably)
        sees once this one recorded a verdict: the one that counts now, read
        again, since the person may have ruled while the model was asked.
        """
        recorded = next(
            (
                effect for effect, done in zip(outcome.effects, applied, strict=True)
                if done.applied and isinstance(effect, RecordVerdict)
            ),
            None,
        )
        if recorded is None:
            return ctx
        if ctx.apply:
            verdict = await current_verdict_for_mail(self._db, view.message_id)
        elif ctx.verdict is not None and ctx.verdict.by_person:
            verdict = ctx.verdict
        else:
            verdict = VerdictView(
                is_spam=recorded.is_spam, source=VerdictSource.AI, reasoning=recorded.reasoning,
                created_at=None,
            )
        return replace(ctx, verdict=verdict)

    async def _load_view(self, row: Mapping[str, Any]) -> MessageView | None:
        message_id = row.get("message_id")
        account_id = row["account_id"]
        msg_key = row["msg_key"]

        async with self._db.session() as session:
            if message_id is not None:
                view = await load_message_view(session, message_id)
                if view is not None:
                    return view

            # message_id is stale (a UIDVALIDITY resync or another client's
            # move assigned a new row) -- msg_key is the durable identity.
            resolved_id = await session.scalar(
                select(Message.id).where(
                    Message.account_id == account_id, Message.msg_key == msg_key,
                    Message.expunged_at.is_(None),
                ).order_by(Message.created_at.desc()).limit(1)
            )
            return await load_message_view(session, resolved_id) if resolved_id else None

    async def _push_next_attempt(self, item_id: uuid.UUID, delay_seconds: float) -> None:
        async with self._db.session() as session:
            await session.execute(
                text(
                    "UPDATE pipeline_runs SET next_attempt_at = now() + make_interval(secs => :s) "
                    "WHERE id = :id AND status = 'pending'"
                ),
                {"id": item_id, "s": delay_seconds},
            )

    async def _retry_transient(self, row: Mapping[str, Any], error: str, code: str) -> None:
        settings = self._pipeline_settings()
        max_attempts = int(settings.get("max_attempts", 5))
        item_id, worker_id = row["id"], str(row["claimed_by"])
        if row["attempts"] >= max_attempts:
            await self._finish_failed(row, error, code)
            return
        delay = compute_backoff(
            row["attempts"],
            base_seconds=float(settings.get("base_delay_seconds", 2.0)),
            cap_seconds=float(settings.get("max_delay_seconds", 60.0)),
        )
        await self._work_queue.retry(
            item_id, worker_id=worker_id,
            next_attempt_at=datetime.now(timezone.utc) + timedelta(seconds=delay),
            last_error=error, error_class=code,
        )

    async def _finish_failed(
        self, row: Mapping[str, Any], error: str, code: str, *, stage_id: str | None = None,
    ) -> None:
        async with self._db.session() as session:
            await session.execute(
                text(
                    "UPDATE pipeline_runs SET failed_stage = :failed_stage, finished_at = now() "
                    "WHERE id = :id"
                ).bindparams(sealed_param(PipelineRun.failed_stage)),
                {"id": row["id"], "failed_stage": stage_id},
            )
        await self._work_queue.fail(
            row["id"], worker_id=str(row["claimed_by"]), last_error=error, error_class=code,
        )

    async def _finish_ok(self, row: Mapping[str, Any], outcome: _RunResult) -> None:
        async with self._db.session() as session:
            await session.execute(
                text(
                    "UPDATE pipeline_runs SET trace = :trace, "
                    "skip_reason = :skip_reason, "
                    "pipeline_rev = :pipeline_rev, halted_at_stage = :halted_at_stage, "
                    "model_calls = model_calls + :model_calls, awaits_agreement = :awaits, "
                    "started_at = COALESCE(started_at, now()), finished_at = now() "
                    "WHERE id = :id"
                ).bindparams(
                    sealed_param(PipelineRun.trace), sealed_param(PipelineRun.halted_at_stage),
                ),
                {
                    "id": row["id"], "trace": list(outcome.trace) or None,
                    "skip_reason": outcome.skip_reason, "pipeline_rev": outcome.pipeline_rev,
                    "halted_at_stage": outcome.halted_at_stage, "model_calls": outcome.model_calls,
                    "awaits": outcome.awaits_agreement,
                },
            )
        await self._work_queue.complete(
            row["id"], worker_id=str(row["claimed_by"]), status=outcome.status,
        )
        if self._event_ring is not None:
            await self._event_ring.add(
                row["account_id"], "pipeline.run_finished",
                {
                    "run_id": str(row["id"]), "status": outcome.status,
                    "halted_at": outcome.halted_at_stage,
                },
            )


def _filed_since(row: Mapping[str, Any], view: MessageView) -> bool:
    """Whether the message was filed elsewhere since it arrived: it is in
    another folder than the run knows of. A run that knows of none cannot
    tell, and leaves it alone. A dry run has no arrival to compare with."""
    return "folder_id" in row and row["folder_id"] != view.folder.id


async def _execute(stage: Stage, view: MessageView, ctx: RunContext) -> StageOutcome:
    """Run one stage. One whose AI provider the person has not agreed to is
    left out rather than holding up the rules after it: their mail works
    without it, and the run is made up for once they agree."""
    try:
        return await stage.execute(view, ctx)
    except StageNotAgreed:
        return StageOutcome(
            matched=False, detail="left out: you have not agreed to the AI provider",
            awaits_agreement=True,
        )


def _trace_entry(
    stage_def: StageDefinition,
    outcome: StageOutcome,
    *,
    applied: list[AppliedEffect] | None = None,
) -> dict[str, Any]:
    return {
        "stage_id": stage_def.stage_id,
        "type": stage_def.type,
        "matched": outcome.matched,
        "detail": outcome.detail,
        "halt": outcome.halt,
        "effects": [effect_codec.effect_to_dict(e) for e in outcome.effects],
        "applied": [
            {
                "effect": effect_codec.effect_to_dict(a.effect),
                "applied": a.applied, "detail": a.detail,
            }
            for a in (applied or [])
        ],
        "usage": (
            {"model": outcome.usage.model, "latency_ms": outcome.usage.latency_ms}
            if outcome.usage else None
        ),
    }


__all__ = ["QUEUE_NAME", "PipelineRunner"]

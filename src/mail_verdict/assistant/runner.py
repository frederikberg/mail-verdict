"""
The assistant's worker, and the operations that start, answer and stop its
runs.

A run is a row of assistant_runs, not a request: saying something stores
the message, inserts a `queued` run and wakes the worker. The worker in
this process claims queued runs (FOR UPDATE SKIP LOCKED) under a lease it
renews while it works (loop.py does the work), up to
`assistant.max_concurrent_runs` at a time. Each claim has an id of its own,
which every write and renewal checks, so a task whose lease ran out is
locked out even when this same process claims the run again. A partial
unique index allows one
active run per chat, so two requests can never start two.

A run belongs to a person and is worked on with their content open. Only runs
of people who are unlocked are claimed. When somebody is locked while their
run is at work, the run goes back to `queued` as it stands and continues once
their keys arrive, which wakes the worker: what it had finished stays
finished, and a change it had begun is told apart like after a crash.

Two timers, each behind its own advisory lock:

- reclaim: a `running` run whose lease ran out -- its process died -- is
  queued again and continues from its row. loop.py makes sure a change that
  had begun is not made a second time.
- expiry: an item left open past its `expires_at` turns `expired`; its run
  goes on and tells the model nobody answered. A locked person's items wait
  for their keys.

The operations here are what the routes call. Each takes the chat's lock
(store.chat_write), so a message, an answer and a stop are decided one
after the other: the first answer to a card wins, and a later one sees the
card answered.

The live event stream is per process, so this assumes one replica for what
clients see; the leases keep runs correct with more than one.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text

from mail_verdict.api.assistant_schemas import ChatItem, ChatSummary, ItemAnswer
from mail_verdict.assistant.loop import (
    DECLINED_BY_MESSAGE,
    HELD_NOTES,
    STOPPED,
    SYSTEM_NOTES,
    ModelFactory,
    RunWorker,
    close_open_turn,
    finish_run,
    queue_note_run,
    record_unknown_outcome,
    sent_line,
    setup_exempt,
    tool_calls,
)
from mail_verdict.assistant.model import APP_NOTE_PREFIX, build_model
from mail_verdict.assistant.setup.requests import NOT_THE_PASSWORD, typed_secret_taken_back
from mail_verdict.assistant.store import (
    WAITING_KINDS,
    ChatWrite,
    chat_summary,
    chat_write,
    item_out,
    items_naming,
    waiting_item_id,
)
from mail_verdict.assistant.tools.base import ToolSpec
from mail_verdict.auth.scope import Scope
from mail_verdict.background.people import PersonTimer, opened
from mail_verdict.config.loader import AssistantConfig
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import (
    AssistantItem,
    AssistantModelMessage,
    AssistantRun,
)
from mail_verdict.queue.notify import ReconciliationTimer
from mail_verdict.seal.keys import Arrivals, unlocked
from mail_verdict.settings.service import get_settings_service
from mail_verdict.usage.allowance import allowance_for

logger = logging.getLogger(__name__)

RECLAIM_LOCK_KEY = 761_036_100
EXPIRY_LOCK_KEY = 761_036_200
ACTIVE_STATES = ("queued", "running", "waiting")
_ANSWERABLE = ("confirmation", "send_preview", "rule_proposal", "notice", "secret_request")
# What each decision turns a card into.
_DECISION_STATES: dict[str, dict[str, str]] = {
    "confirmation": {
        "approve": "approved", "approve_selected": "partly_approved", "decline": "declined",
    },
    "send_preview": {
        "send": "sent", "edit": "editing", "keep": "kept_as_draft", "decline": "declined",
    },
    "rule_proposal": {"accept": "accepted", "decline": "declined"},
    "secret_request": {"cancel": "cancelled"},
    "notice": {"continue": "answered", "stop": "answered", NOT_THE_PASSWORD: "answered"},
}
# A yes whose change the work ended before making: what the person is told.
_NOT_MADE: dict[tuple[str, str], str] = {
    ("send_preview", "sent"): "“{title}” was not sent: the work ended before it went out.",
    ("rule_proposal", "accepted"): "“{title}” was not saved: the work ended before it was.",
}


class RunActive(Exception):
    """The chat has a run in progress (409 `run_active`)."""


class AlreadyAnswered(Exception):
    """The item is no longer open (409 `already_answered`); `item` is how
    it is now."""

    def __init__(self, item: ChatItem) -> None:
        super().__init__("already_answered")
        self.item = item


class InvalidDecision(ValueError):
    """The decision is not one of the item's actions (422)."""


class ItemNotFound(LookupError):
    """No such item in the chat (404)."""


def _now() -> datetime:
    return datetime.now(UTC)


async def _active_run(write: ChatWrite) -> AssistantRun | None:
    run: AssistantRun | None = await write.session.scalar(
        select(AssistantRun)
        .where(AssistantRun.chat_id == write.chat.id, AssistantRun.status.in_(ACTIVE_STATES))
        .with_for_update()
    )
    return run


async def _turn_calls(write: ChatWrite, run: AssistantRun) -> list[Any]:
    turn = run.pending.get("turn")
    if not turn:
        return []
    content = await write.session.scalar(
        select(AssistantModelMessage.content).where(
            AssistantModelMessage.chat_id == write.chat.id,
            AssistantModelMessage.epoch == turn["epoch"],
            AssistantModelMessage.seq == turn["seq"],
        )
    )
    return tool_calls(content or [])


async def _open_items(write: ChatWrite, run_id: uuid.UUID) -> list[AssistantItem]:
    return list((await write.session.scalars(
        select(AssistantItem)
        .where(
            AssistantItem.chat_id == write.chat.id, AssistantItem.run_id == run_id,
            AssistantItem.state == "open", AssistantItem.kind.in_(WAITING_KINDS),
        )
        .order_by(AssistantItem.seq)
        .with_for_update()
    )).all())


def _closing_changes(item: AssistantItem, state: str, answer: ItemAnswer | None) -> dict[str, Any]:
    changes: dict[str, Any] = {"actions": []}
    if item.kind != "notice":
        changes["state"] = state
    if answer is not None:
        changes["answer"] = answer.model_dump(mode="json")
    return changes


async def abandon_turn(
    write: ChatWrite, run: AssistantRun, *, decision: str, reason: str,
) -> None:
    """
    Close a run's waiting cards without carrying anything out: each open
    one is declined (answer `decision`), and every call of the open turn
    without a result is given `reason`. A card answered with a yes whose
    change had not been made yet says so: a confirmation in its rows, a
    send preview or rule proposal turns `declined` with a notice. A change
    that had begun is reported as of unknown outcome, not as not done.
    """
    answer = ItemAnswer(decision=decision, at=_now())
    for item in await _open_items(write, run.id):
        state = "answered" if item.kind == "notice" else "declined"
        write.update_item(item, _closing_changes(item, state, answer), state=state)
    calls = await _turn_calls(write, run)
    begun = dict(run.pending.get("begun", {}))
    for call in calls:
        if call.id in begun:
            await record_unknown_outcome(write, run, call, begun[call.id])
    done = set(run.pending.get("results", {}))
    for item_id in set(run.pending.get("waiting", {}).values()):
        card = await write.item(uuid.UUID(item_id))
        if card is None:
            continue
        unmade_calls = [r for r in card.internal.get("calls", []) if r["id"] not in done]
        if not unmade_calls:
            continue
        answered = str(card.payload.get("state"))
        if card.kind == "confirmation" and answered in ("approved", "partly_approved"):
            unmade = {row_id for record in unmade_calls for row_id in record["row_ids"]}
            write.update_item(card, {"rows": [
                {**r, "outcome": "skipped", "outcome_text": "Not done: the work ended first."}
                if r["id"] in unmade and r.get("outcome") is None else r
                for r in card.payload["rows"]
            ]})
        elif (card.kind, answered) in _NOT_MADE:
            write.update_item(card, {"state": "declined"}, state="declined")
            write.add_item("notice", {
                "level": "warning", "code": "other",
                "text": _NOT_MADE[(card.kind, answered)].format(
                    title=card.payload.get("subject") or card.payload.get("title") or "",
                ),
            }, run_id=run.id)
    await close_open_turn(write, run, calls, reason)


def message_content(
    text_: str, attachment_ids: list[uuid.UUID], content_types: dict[uuid.UUID, str],
    timezone: str | None,
) -> list[dict[str, Any]]:
    """A person's message as the model reads it: when it was sent, the
    text, and each attachment as an image or a document."""
    blocks: list[dict[str, Any]] = [
        {"type": "text", "text": f"{sent_line(timezone, _now())}\n{text_}"},
    ]
    for attachment_id in attachment_ids:
        kind = "document" if content_types[attachment_id] == "application/pdf" else "image"
        blocks.append({
            "type": kind,
            "source": {"type": "attachment", "attachment_id": str(attachment_id)},
        })
    return blocks


async def queue_message(
    db: DatabaseConnection, chat_id: uuid.UUID, *, text_: str, attachments: list[Any],
    timezone: str | None, client_id: str | None, chips: list[dict[str, Any]] | None = None,
) -> tuple[ChatSummary, ChatItem]:
    """
    Store a person's message and queue a run on it. A waiting card of the
    chat is declined by it first.

    Args:
        db: Database connection
        chat_id: The chat
        text_: What they wrote
        attachments: Attachment rows of this chat to send with it
        timezone: The device's IANA zone
        client_id: Repeating a request with it answers with the first one's item
        chips: What the chat was opened on, for its first message

    Raises:
        RunActive: The assistant is still working in this chat
    """
    async with chat_write(db, chat_id) as write:
        if client_id is not None:
            earlier = await write.session.scalar(
                select(AssistantItem).where(
                    AssistantItem.chat_id == chat_id, AssistantItem.client_id == client_id,
                )
            )
            if earlier is not None:
                waiting = await waiting_item_id(write.session, chat_id)
                return chat_summary(write.chat, waiting), item_out(earlier)
        run = await _active_run(write)
        if run is not None and run.status != "waiting":
            raise RunActive(str(run.id))
        held: list[str] = []
        if run is not None:
            held = run.pending.get(HELD_NOTES, [])
            await abandon_turn(write, run, decision="message", reason=DECLINED_BY_MESSAGE)
            await finish_run(write, run, "done")
        payload = {
            "text": text_, "chips": chips or [],
            "attachments": [
                {"id": str(a.id), "filename": a.filename, "content_type": a.content_type,
                 "size_bytes": a.size_bytes}
                for a in attachments
            ],
        }
        item = write.add_item("user_message", payload, client_id=client_id)
        settings = get_settings_service().get_for_user("assistant", write.chat.user_id)
        new_run = AssistantRun(
            id=uuid.uuid4(), user_id=write.chat.user_id, chat_id=chat_id, kind="message",
            status="queued", step_budget=int(settings["max_steps_per_run"]), timezone=timezone,
            exempt=await setup_exempt(write.session, write.chat),
            pending={"user_message": {"content": [
                *({"type": "text", "text": f"{APP_NOTE_PREFIX} {note}"} for note in held),
                *message_content(
                    text_, [a.id for a in attachments],
                    {a.id: a.content_type for a in attachments}, timezone,
                ),
            ]}},
        )
        write.session.add(new_run)
        if write.chat.title_source == "auto" and not write.chat.title:
            first_line = text_.strip().splitlines()[0] if text_.strip() else "New chat"
            write.chat.title = first_line[:60] + ("…" if len(first_line) > 60 else "")
        write.touch(status="running", preview=text_)
        await write.session.flush()
        result = chat_summary(write.chat, None), item_out(item)
    wake()
    return result


async def continue_chat(db: DatabaseConnection, chat_id: uuid.UUID, note: str) -> bool:
    """
    Let the assistant carry on by itself after something happened outside
    the conversation (a secret was saved, a secret request was cancelled):
    `note` is added for the model only, and a run is queued on it. While a
    run is in progress the note is held by that run and delivered once it
    ends (RunWorker.finish).

    Returns:
        False when the run would count against an allowance that is used
        up; the note is then not added
    """
    async with chat_write(db, chat_id) as write:
        active = await _active_run(write)
        if active is not None:
            active.pending = {
                **active.pending, HELD_NOTES: [*active.pending.get(HELD_NOTES, []), note],
            }
            return True
        queued = await queue_note_run(db, write, note)
    if queued:
        wake()
    return queued


async def queue_compaction(db: DatabaseConnection, chat_id: uuid.UUID) -> ChatSummary:
    """
    Queue a run that summarises the chat's earlier messages.

    Raises:
        RunActive: The assistant is still working in this chat
    """
    async with chat_write(db, chat_id) as write:
        if await _active_run(write) is not None:
            raise RunActive(str(chat_id))
        write.session.add(AssistantRun(
            id=uuid.uuid4(), user_id=write.chat.user_id, chat_id=chat_id, kind="compact",
            status="queued", step_budget=1,
            exempt=await setup_exempt(write.session, write.chat),
        ))
        write.touch(status="running")
        await write.session.flush()
        summary = chat_summary(write.chat, None)
    wake()
    return summary


async def answer_item(
    db: DatabaseConnection, chat_id: uuid.UUID, item_id: uuid.UUID, *, decision: str,
    row_ids: list[uuid.UUID] | None, from_identity_id: uuid.UUID | None, device: str | None,
) -> ChatItem:
    """
    Press a button of a waiting item. The first answer wins. An item past
    its expiry is expired first, as the sweep would, and refused. An
    answered card's run is queued at once, so a yes is carried out
    without waiting for the turn's other cards. A card whose run has ended
    or is being stopped is closed unanswered and refused: nothing would
    carry its yes out.

    Raises:
        ItemNotFound: No such item in the chat
        AlreadyAnswered: The item is no longer open, or its run is over
        InvalidDecision: `decision` is not one of its actions, or the rows
            named are not its own
    """
    secret_note: str | None = None
    taken_back: str | None = None
    orphaned: ChatItem | None = None
    await expire_item(db, chat_id, item_id)
    async with chat_write(db, chat_id) as write:
        item = await write.item(item_id)
        if item is None:
            raise ItemNotFound(str(item_id))
        # The notice of a typed secret belongs to the chat, not to a run, and
        # never makes it wait: it is answerable while it offers its action.
        typed_secret = item.kind == "notice" and item.payload.get("code") == "secret_in_message"
        is_open = bool(item.payload.get("actions")) and item.payload.get("answer") is None \
            if typed_secret else item.state == "open"
        if item.kind not in _ANSWERABLE or not is_open or (
                item.expires_at is not None and item.expires_at < _now()):
            raise AlreadyAnswered(item_out(item))
        run = await write.session.scalar(
            select(AssistantRun).where(AssistantRun.id == item.run_id).with_for_update()
        ) if item.run_id else None
        of_the_chat = item.kind == "secret_request" or typed_secret
        if not of_the_chat and (
                run is None or run.status not in ACTIVE_STATES or run.stop_requested):
            # Its run has ended or is stopping, so nothing would carry a yes
            # out: the item closes unanswered and the answer is refused.
            closed = "answered" if item.kind == "notice" else "declined"
            write.update_item(item, _closing_changes(item, closed, None), state=closed)
            orphaned = item_out(item)
        else:
            if decision not in {a["id"] for a in item.payload.get("actions", [])}:
                raise InvalidDecision(decision)
            state = _DECISION_STATES[item.kind][decision]
            answer = ItemAnswer(decision=decision, at=_now(), device=device)
            internal = dict(item.internal)
            if decision == "approve_selected":
                own = {r["id"] for r in item.payload["rows"]}
                chosen = {str(r) for r in row_ids or []}
                if not chosen or not chosen <= own:
                    raise InvalidDecision("row_ids")
                internal["selected_row_ids"] = sorted(chosen)
                if chosen == own:
                    state = "approved"
            if decision == "send" and from_identity_id is not None:
                options = {
                    str(o.get("identity_id")) for o in item.payload.get("from_options", [])
                } | {str(item.payload["from_identity"].get("identity_id"))}
                if str(from_identity_id) not in options:
                    raise InvalidDecision("from_identity_id")
                internal["from_identity_id"] = str(from_identity_id)
            write.update_item(item, _closing_changes(item, state, answer), state=state,
                              internal=internal)
            if decision == NOT_THE_PASSWORD:
                taken_back = str(item.internal["secret_name"])
            elif item.kind == "secret_request":
                secret_note = (
                    f"The person cancelled the request for the secret "
                    f"“{item.payload.get('secret_name')}”."
                )
            elif run is not None and run.status == "waiting":
                if item.kind == "notice" and decision == "stop":
                    await abandon_turn(write, run, decision="stop", reason=STOPPED)
                    await finish_run(write, run, "stopped", stopped_notice=True)
                elif item.kind == "notice" and (
                        await allowance_for(db, write.chat.user_id)).exhausted:
                    await finish_run(write, run, "done", notice=(
                        "warning", "allowance_exhausted",
                        "This month's allowance for the assistant is used up.",
                    ))
                else:
                    if item.kind == "notice":
                        settings = get_settings_service().get_for_user(
                            "assistant", write.chat.user_id,
                        )
                        run.step_budget += int(settings["max_steps_per_run"])
                        # Going on counts against the allowance, in a setup
                        # chat too.
                        run.exempt = False
                    # The run acts on this answer now and waits again for any
                    # card of the turn still open (loop.py, process_turn).
                    run.status = "queued"
                    write.touch(status="running")
            result = item_out(item)
    if orphaned is not None:
        raise AlreadyAnswered(orphaned)
    if secret_note is not None:
        await continue_chat(db, chat_id, secret_note)
    if taken_back is not None:
        await typed_secret_taken_back(db, chat_id, taken_back)
    wake()
    return result


async def stop_chat(db: DatabaseConnection, chat_id: uuid.UUID) -> ChatSummary:
    """End the chat's run. Changes already made stay; a waiting card is
    declined; the run in progress stops at its next step."""
    stop_run_id: uuid.UUID | None = None
    async with chat_write(db, chat_id) as write:
        run = await _active_run(write)
        if run is not None and run.status == "running":
            run.stop_requested = True
            stop_run_id = run.id
        elif run is not None:
            await abandon_turn(write, run, decision="stop", reason=STOPPED)
            if "user_message" in run.pending:
                await finish_run(write, run, "stopped", notice=(
                    "info", "stopped", "Stopped before the assistant read your message.",
                ))
            else:
                await finish_run(write, run, "stopped", stopped_notice=True)
        await write.session.flush()
        summary = chat_summary(write.chat, await waiting_item_id(write.session, chat_id))
    if stop_run_id is not None and _runner is not None:
        _runner.request_stop(stop_run_id)
    return summary


class AssistantRunner:
    """Claims queued runs and works on them; runs the two timers."""

    def __init__(
        self, db: DatabaseConnection, config: AssistantConfig, *,
        model_factory: ModelFactory = build_model, tools: dict[str, ToolSpec] | None = None,
    ) -> None:
        """
        Args:
            db: Database connection
            config: The `assistant` config section
            model_factory: Builds the model from the assistant settings
            tools: Every tool by name; the registry's when None
        """
        from mail_verdict.assistant.tools.registry import all_tools

        self.db = db
        self.config = config
        self.model_factory = model_factory
        self.tools = all_tools() if tools is None else tools
        self.worker_id = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        self._arrivals: Arrivals | None = None
        self._stops: dict[uuid.UUID, asyncio.Event] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._loop_task: asyncio.Task[None] | None = None
        self._slots = asyncio.Semaphore(config.max_concurrent_runs)
        self.reclaimer = ReconciliationTimer(
            db, RECLAIM_LOCK_KEY, self.reclaim, config.sweep_interval_seconds,
        )
        self.expirer = PersonTimer(
            db, "assistant-expiry", EXPIRY_LOCK_KEY, self.expire, config.sweep_interval_seconds,
        )

    async def start(self) -> None:
        """Start working, and the timers."""
        self._arrivals = unlocked().arrivals()
        self._loop_task = asyncio.create_task(self._loop(), name="assistant-runner")
        await self.reclaimer.start()
        await self.expirer.start()

    async def stop(self) -> None:
        """Stop working. A run in progress keeps its row and is reclaimed
        once its lease runs out."""
        await self.reclaimer.stop()
        await self.expirer.stop()
        if self._loop_task is not None:
            self._loop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._loop_task
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def wake(self) -> None:
        """Look for queued runs now."""
        if self._arrivals is not None:
            self._arrivals.nudge()

    def request_stop(self, run_id: uuid.UUID) -> None:
        """Ask a run this process works on to stop now, mid model call."""
        event = self._stops.get(run_id)
        if event is not None:
            event.set()

    async def claim(self) -> tuple[uuid.UUID, str, uuid.UUID] | None:
        """Take the oldest queued run of somebody who is unlocked under a
        lease: its id, the id of this claim, which no other claim shares
        (RunWorker), and whose run it is; None when nothing is queued."""
        claim_id = f"{self.worker_id}:{uuid.uuid4().hex[:12]}"
        async with self.db.session() as session:
            claimed = (await session.execute(
                text(
                    "UPDATE assistant_runs SET status = 'running', claimed_by = :me, "
                    "lease_until = now() + make_interval(secs => :lease), "
                    "started_at = coalesce(started_at, now()) "
                    "WHERE id = (SELECT id FROM assistant_runs WHERE status = 'queued' "
                    "AND user_id = ANY(:people) "
                    "ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED) RETURNING id, user_id"
                ),
                {"me": claim_id, "lease": self.config.run_lease_seconds,
                 "people": unlocked().ready_people()},
            )).one_or_none()
        return None if claimed is None else (claimed.id, claim_id, claimed.user_id)

    async def work_on(self, run_id: uuid.UUID, claim_id: str, user_id: uuid.UUID) -> None:
        """Work on a claimed run for its person, renewing its lease
        meanwhile. A run whose person is locked goes back to the queue."""
        async with opened(self.db, user_id) as (_, result):
            await self._work_on(run_id, claim_id)
        if result.locked:
            await self._put_back(run_id, claim_id)

    async def _work_on(self, run_id: uuid.UUID, claim_id: str) -> None:
        stop_event = asyncio.Event()
        self._stops[run_id] = stop_event
        worker = RunWorker(
            self.db, run_id=run_id, claim_id=claim_id,
            model_factory=self.model_factory, tools=self.tools, stop_event=stop_event,
        )
        work = asyncio.ensure_future(worker.execute())
        try:
            while not work.done():
                await asyncio.wait({work}, timeout=self.config.run_lease_seconds / 3)
                if not work.done() and not await self._renew(run_id, claim_id):
                    work.cancel()
            [ended] = await asyncio.gather(work, return_exceptions=True)
            if isinstance(ended, Exception):
                raise ended
        except asyncio.CancelledError:
            # Shutting down: the run keeps its row and is reclaimed later.
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
            raise
        finally:
            if self._stops.get(run_id) is stop_event:
                del self._stops[run_id]

    async def _put_back(self, run_id: uuid.UUID, claim_id: str) -> None:
        """Queue the run again as its row stands. Nothing here is content."""
        async with self.db.session() as session:
            await session.execute(
                text(
                    "UPDATE assistant_runs SET status = 'queued', claimed_by = NULL, "
                    "lease_until = NULL "
                    "WHERE id = :id AND claimed_by = :me AND status = 'running'"
                ),
                {"id": run_id, "me": claim_id},
            )

    async def _renew(self, run_id: uuid.UUID, claim_id: str) -> bool:
        async with self.db.session() as session:
            renewed = await session.scalar(
                text(
                    "UPDATE assistant_runs SET lease_until = now() + make_interval(secs => :lease) "
                    "WHERE id = :id AND claimed_by = :me AND status = 'running' RETURNING id"
                ),
                {"id": run_id, "me": claim_id, "lease": self.config.run_lease_seconds},
            )
        return renewed is not None

    async def drain(self) -> int:
        """Work on queued runs one after the other until none is left.
        Returns how many."""
        count = 0
        while (claimed := await self.claim()) is not None:
            await self.work_on(*claimed)
            count += 1
        return count

    async def _loop(self) -> None:
        assert self._arrivals is not None
        while True:
            await self._slots.acquire()
            try:
                claimed = await self.claim()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Claiming an assistant run failed")
                claimed = None
            if claimed is None:
                self._slots.release()
                await self._arrivals.wait(self.config.poll_interval_seconds)
                continue
            task = asyncio.create_task(self._work_and_release(*claimed))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _work_and_release(
        self, run_id: uuid.UUID, claim_id: str, user_id: uuid.UUID,
    ) -> None:
        try:
            await self.work_on(run_id, claim_id, user_id)
        except Exception:
            logger.exception("Assistant run raised", extra={"run_id": str(run_id)})
        finally:
            self._slots.release()

    async def reclaim(self) -> None:
        """Queue again every running run whose lease ran out."""
        async with self.db.session() as session:
            reclaimed = (await session.execute(
                text(
                    "UPDATE assistant_runs SET status = 'queued', claimed_by = NULL, "
                    "lease_until = NULL WHERE status = 'running' AND lease_until < now() "
                    "RETURNING id"
                )
            )).all()
        if reclaimed:
            logger.warning("Reclaimed assistant runs", extra={"count": len(reclaimed)})
            self.wake()

    async def expire(self, scope: Scope) -> None:
        """Turn the person's items left open past their expiry `expired`, and
        let their runs go on."""
        async with self.db.session() as session:
            due = (await session.execute(
                select(AssistantItem.id, AssistantItem.chat_id).where(
                    AssistantItem.user_id == scope.require_user(),
                    AssistantItem.state == "open", AssistantItem.expires_at.is_not(None),
                    AssistantItem.expires_at < _now(),
                ).limit(200)
            )).all()
        for item_id, chat_id in due:
            await expire_item(self.db, chat_id, item_id)
        if due:
            self.wake()


async def expire_item(db: DatabaseConnection, chat_id: uuid.UUID, item_id: uuid.UUID) -> None:
    """Expire one open item whose time ran out, and let its run go on."""
    with contextlib.suppress(LookupError):
        async with chat_write(db, chat_id) as write:
            item = await write.item(item_id)
            if item is None or item.state != "open" or item.expires_at is None \
                    or item.expires_at >= _now():
                return
            changes = _closing_changes(item, "expired", None)
            if item.kind == "confirmation":
                changes["rows"] = [
                    {**r, "outcome": "skipped", "outcome_text": "Not answered in time."}
                    if r.get("outcome") is None else r
                    for r in item.payload["rows"]
                ]
            write.update_item(item, changes, state="expired")
            run = await write.session.scalar(
                select(AssistantRun).where(AssistantRun.id == item.run_id).with_for_update()
            ) if item.run_id else None
            if run is None or run.status != "waiting" or await _open_items(write, run.id):
                return
            if item.kind == "notice":
                await finish_run(write, run, "done", notice=(
                    "info", "expired", "Not answered. Nothing was changed.",
                ))
            else:
                run.status = "queued"
                write.touch(status="running")


async def mark_send_cancelled(db: DatabaseConnection, outbox_id: uuid.UUID) -> None:
    """A send the assistant made was taken back through undo-send: its send
    preview turns `cancelled` and its receipt row reads as taken back, so no
    device keeps saying "Sent", and the model is told the mail was not
    sent (no run starts for it)."""
    async with db.session() as session:
        found = await items_naming(session, f"outbox:{outbox_id}")
    for chat_id, item_id in found:
        with contextlib.suppress(LookupError):
            async with chat_write(db, chat_id) as write:
                item = await write.item(item_id)
                if item is None or item.payload.get("state") != "sent":
                    continue
                write.update_item(item, {"state": "cancelled"}, state="cancelled")
                await _retire_send_receipt(write, outbox_id)
                subject = item.payload.get("subject")
                of = f" “{subject}”" if subject else ""
                await add_system_note(write, (
                    f"The person took back the send of the draft{of} within its undo window. "
                    "The mail was not sent."
                ))


async def _retire_send_receipt(write: ChatWrite, pending_send_id: uuid.UUID) -> None:
    """The receipt rows of a send now taken back read as undone."""
    receipts = (await write.session.scalars(
        select(AssistantItem).where(
            AssistantItem.chat_id == write.chat.id, AssistantItem.kind == "receipt",
        )
    )).all()
    for receipt in receipts:
        taken = {
            row_id for row_id, entry in receipt.internal.get("undo", {}).items()
            if (entry.get("data") or {}).get("pending_send_id") == str(pending_send_id)
        }
        if taken:
            write.update_item(receipt, {"rows": [
                {**r, "status": "undone", "can_undo": False} if r["id"] in taken else r
                for r in receipt.payload["rows"]
            ]})


async def add_system_note(write: ChatWrite, note: str) -> None:
    """
    Leave the model a note about something that happened outside a run,
    without starting one. It joins the conversation as a system message,
    which the request places where the provider accepts one. While a run is
    between a turn's tool calls and their results the note waits in the run
    and follows the results.
    """
    run = await _active_run(write)
    last = await write.session.scalar(
        select(AssistantModelMessage).where(
            AssistantModelMessage.chat_id == write.chat.id,
            AssistantModelMessage.epoch == write.chat.context_epoch,
        ).order_by(AssistantModelMessage.seq.desc()).limit(1)
    )
    open_turn = last is not None and last.role == "assistant" and any(
        isinstance(b, dict) and b.get("type") == "tool_use" for b in last.content
    )
    if run is not None and open_turn:
        run.pending = {**run.pending, SYSTEM_NOTES: [*run.pending.get(SYSTEM_NOTES, []), note]}
        return
    await write.append_model_message("system", note)


class StoreChatWriter:
    """Writes the items of tools that keep a card up to date after their
    call (account setup: the connection test, a secret request) through
    the same chat lock, versions and announcements as everything else
    (assistant/setup/chat.py's ChatWriter)."""

    def __init__(self, db: DatabaseConnection) -> None:
        self.db = db

    async def add_item(
        self, chat_id: uuid.UUID, run_id: uuid.UUID | None, fields: dict[str, Any],
    ) -> uuid.UUID:
        """Append an item; `fields` are its kind's own, `kind` included."""
        payload = {k: v for k, v in fields.items() if k not in ("kind", "fallback_text")}
        async with chat_write(self.db, chat_id) as write:
            row = write.add_item(
                str(fields["kind"]), payload, run_id=run_id, state=fields.get("state"),
            )
            return row.id

    async def update_item(
        self, chat_id: uuid.UUID, item_id: uuid.UUID, fields: dict[str, Any],
    ) -> None:
        """Set fields of an item."""
        changes = {k: v for k, v in fields.items() if k not in ("kind", "fallback_text")}
        async with chat_write(self.db, chat_id) as write:
            row = await write.item(item_id)
            if row is not None:
                write.update_item(row, changes, state=changes.get("state"))

    async def carry_on(self, chat_id: uuid.UUID, note: str) -> None:
        """Let the assistant go on by itself (continue_chat)."""
        if not await continue_chat(self.db, chat_id, note):
            logger.warning("A note for the assistant was not added: the allowance is used up",
                           extra={"chat_id": str(chat_id)})


_runner: AssistantRunner | None = None


def init_runner(runner: AssistantRunner) -> None:
    """Make `runner` the one the operations wake."""
    global _runner
    _runner = runner


def get_runner() -> AssistantRunner | None:
    """The runner of this process, if one is running."""
    return _runner


def reset_runner() -> None:
    """Forget the runner (tests, shutdown)."""
    global _runner
    _runner = None


def wake() -> None:
    """Wake this process's runner, if it has one."""
    if _runner is not None:
        _runner.wake()

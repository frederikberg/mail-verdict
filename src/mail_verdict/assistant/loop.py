"""
Working on one run: calling the model, carrying out its tool calls, pausing
where a change needs a yes, and finishing.

A run's progress lives in its row, never in this process: `pending` holds
the open model turn -- which turn it is, the results of the calls already
made, the calls waiting on a card, the changing calls that have begun. So
any worker can pick a run up where another left it (runner.py), and a
reclaimed run never carries out a change twice: a change recorded as begun
but not finished is reported to the model and in a receipt as of unknown
outcome, and is not tried again. Reading calls are simply made again. A
person locked in the middle ends the pass the same way: PersonLocked passes
every handler here, and nothing can be recorded without their keys, so a tool
that swallowed it cannot pass its failure off as an answer.

One step is one model call. Per turn:

- `end_turn`: the run is done.
- `tool_use`: each call is checked against its tool's input model. A
  reading call runs, as a step of the turn's activity line. A changing
  call is planned first; policy.must_confirm() on the plan's kind decides
  whether it waits. One that need not wait runs at once and leaves receipt
  rows; the ones that must wait become cards -- a kind in EXCLUSIVE_KINDS
  a card of its own (a send preview, a rule proposal, a confirmation),
  the others one confirmation together -- and the run waits for a person.
  The bulk rule counts the things every call of that kind in the run
  changes so far, over all its turns, not one call alone. A card is acted on as soon as it is
  answered (its yes carried out, its no recorded), and the run goes back
  to waiting for the cards still open. Once every call has a result, all
  results go back to the model in one message and the run goes on.
- `pause_turn`: the provider's own tool (web search) is still at work; the
  turn is sent back as it is.
- `refusal`, `max_tokens`: a notice says so and the run ends. A tool call
  in such a turn is not made; it gets a result saying so, as every tool
  call needs one in the conversation.

A stop asked for while the run works ends it before its next tool call or
model call, and a run that fails ends the same way: every card still open
is closed, a yes not yet carried out says so (runner.abandon_turn), and a
card of a run that is over refuses any later answer.

`run` of a changing tool is reached on exactly two paths: the plan did not
need a yes, or a card carrying that call was answered with a yes (read
under the chat's lock in answer_item(), runner.py). Every sentence a person
reads about a change comes from the tool's plan and result; the model's
own words are only ever the text of an assistant_text item.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.api.assistant_schemas import (
    ActivityStep,
    ConfirmationRow,
    ItemAction,
    ReceiptRow,
    ToolCallDetail,
)
from mail_verdict.assistant import chips as chip_builder
from mail_verdict.assistant.model import (
    APP_NOTE_PREFIX,
    INVALID_ARGUMENTS,
    AssistantUnavailable,
    ChatModel,
    ModelReply,
    ModelUnavailable,
)
from mail_verdict.assistant.policy import (
    EXCLUSIVE_KINDS,
    GONE_FOR_GOOD,
    card_kind,
    must_confirm,
)
from mail_verdict.assistant.store import (
    ChatGone,
    ChatWrite,
    chat_write,
    epoch_messages,
    fallback_text,
)
from mail_verdict.assistant.tools.base import (
    Plan,
    ReceiptDraft,
    ToolContext,
    ToolRefused,
    ToolResult,
    ToolSpec,
)
from mail_verdict.assistant.tools.common import ToolRefusal, plain_reason
from mail_verdict.assistant.tools.notes import notes_for_model
from mail_verdict.auth.scope import Scope
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import (
    Account,
    AssistantAttachment,
    AssistantChat,
    AssistantItem,
    AssistantModelMessage,
    AssistantNotes,
    AssistantRun,
    DavAccount,
)
from mail_verdict.postimap.catching_up import catching_up_since
from mail_verdict.rules.proposals import RuleProposalRefused
from mail_verdict.seal.errors import PersonLocked
from mail_verdict.seal.keys import bind_keys
from mail_verdict.settings.service import get_settings_service
from mail_verdict.usage.allowance import allowance_for
from mail_verdict.usage.recorder import (
    UsageRecorder,
    assistant_purpose,
)

logger = logging.getLogger(__name__)

# The message stays in the conversation, so any next one is answered with it.
_CANNOT_ANSWER = (
    "The assistant cannot answer right now. Your message is kept: write “try again” in a while."
)

# Starters whose chats set up an account; their runs are not counted
# against the allowance until the chat has done what it was opened for,
# within a daily number per user (setup_exempt()).
SETUP_STARTERS = frozenset({"setup_mail", "setup_dav", "fix_account"})
# Where a run keeps how many things its calls changed so far, per kind
# (the bulk rule, policy.py).
BULK_COUNTS = "bulk_counts"
# Where a run keeps the app's notes that arrived while it was working
# (runner.continue_chat); they are delivered once it ends.
HELD_NOTES = "held_notes"
# Notes for the model that wait in the run until the open turn has its results.
SYSTEM_NOTES = "system_notes"
# How often a growing answer is written out while it streams.
STREAM_UPDATE_SECONDS = 1.0
# How the line opening each of the person's messages begins (sent_line).
_SENT = "[Sent"
# How much of a call's result the technical details keep.
_DETAIL_RESULT_CHARS = 2000

DECLINED = "The person declined this change. Nothing was done."
EXPIRED = "Nobody answered in time. Nothing was done."
DECLINED_BY_MESSAGE = (
    "The person wrote a message instead of answering, which declines this change. Nothing "
    "was done."
)
STOPPED = "The person stopped the work before this ran. Nothing was done."
# What the model is asked with the first message of a chat; chips.take_title
# reads the answer.
NAME_THE_CHAT = (
    "End your first answer in this chat with a name for it, two to five words in the person's "
    "language, as [[title:<name>]]. The app shows it in the chat list and removes it from your "
    "answer."
)
# What the model reads after a run the person stopped, so neither the next
# answer nor a summary takes the stopped request up again.
STOPPED_REQUEST = (
    "The person pressed Stop. What they asked for above is abandoned: do not carry it "
    "on, in your next answer or after a summary, unless they ask for it again."
)
# How a receipt row of a change whose outcome is unknown begins.
MIGHT_NOT_BE_DONE = "Might not be done"
NOT_RUN = "Your answer ended before this call could run. Nothing was done."
CUT_OFF = "The answer was cut off before this call was complete. Nothing was done."
# A failed step whose tool gave the person no reason of its own.
NOT_SAID = "It did not work; the assistant was told why."
UNKNOWN_OUTCOME = (
    "The work was interrupted while this change was being made. Whether it was made is "
    "not known: look before trying it again."
)
# What follows the result of a reading call while there is a gap to close.
CATCHING_UP = (
    "[From the app] Their mail and calendars are complete only up to {since} and are still "
    "being caught up with. What seems to be missing here may still arrive: say so rather than "
    "concluding that it does not exist."
)
_SEND_OUTCOMES = {
    "editing": "The person opened the draft to edit and send it themselves. Do not send it.",
    "kept_as_draft": "The person kept the mail as a draft. It was not sent.",
    "declined": "The person declined. Nothing was sent.",
}

ModelFactory = Callable[[dict[str, Any], uuid.UUID], Awaitable[ChatModel]]
# What a tool raises to turn a call down; its text goes to the model.
_REFUSALS: tuple[type[Exception], ...] = (ToolRefused, ToolRefusal, RuleProposalRefused)


def plain_failure(exc: Exception) -> str:
    """Why a call that raised failed, for the person: a refusal the tool
    meant in its own words (plain ones where it passed an endpoint's on),
    anything else as a sentence that gives nothing away."""
    if isinstance(exc, ToolRefusal):
        return plain_reason(exc)
    if isinstance(exc, _REFUSALS):
        return str(exc)
    return "Something went wrong while doing it."


class LostRun(Exception):
    """The run is no longer this worker's: stopped, reclaimed by another
    worker after a lost lease, or its chat was deleted."""


@dataclass(frozen=True)
class Call:
    """One tool call of a model turn."""

    id: str
    name: str
    arguments: dict[str, Any]


def _now() -> datetime:
    return datetime.now(UTC)


def _tool_result(call_id: str, content: str, is_error: bool) -> dict[str, Any]:
    block: dict[str, Any] = {"type": "tool_result", "tool_use_id": call_id, "content": content}
    if is_error:
        block["is_error"] = True
    return block


async def setup_exempt(session: AsyncSession, chat: AssistantChat) -> bool:
    """Whether a run of `chat` is left out of the allowance: a setup chat
    whose sign-in test has not passed yet, while the chat's owner has had
    fewer than `assistant.setup_exempt_runs_per_day` such runs, in any of
    their chats, in the last 24 hours. Opening new setup chats does not
    make more of them."""
    if chat.starter_kind not in SETUP_STARTERS:
        return False
    passed = await session.scalar(
        select(AssistantItem.id).where(
            AssistantItem.chat_id == chat.id, AssistantItem.kind == "connection_test",
            AssistantItem.state == "passed",
        ).limit(1)
    )
    if passed is not None:
        return False
    return await setup_runs_left(session, chat.user_id)


async def setup_runs_left(session: AsyncSession, user_id: uuid.UUID) -> bool:
    """Whether the user has had fewer than
    `assistant.setup_exempt_runs_per_day` runs left out of the allowance in
    the last 24 hours."""
    limit = int(get_settings_service().get_for_user(
        "assistant", user_id)["setup_exempt_runs_per_day"])
    runs = int(await session.scalar(
        select(func.count()).select_from(AssistantRun)
        .join(AssistantChat, AssistantChat.id == AssistantRun.chat_id)
        .where(
            AssistantChat.user_id == user_id, AssistantRun.exempt.is_(True),
            AssistantRun.created_at >= _now() - timedelta(days=1),
        )
    ) or 0)
    return runs < limit


async def queue_note_run(db: DatabaseConnection, write: ChatWrite, note: str) -> bool:
    """
    Queue a run on a note from the app, which the model reads and the person
    does not see. The chat must have no active run.

    Returns:
        False when the run would count against an allowance that is used
        up; nothing is queued then
    """
    exempt = await setup_exempt(write.session, write.chat)
    if not exempt and (await allowance_for(db, write.chat.user_id)).exhausted:
        return False
    settings = get_settings_service().get_for_user("assistant", write.chat.user_id)
    write.session.add(AssistantRun(
        id=uuid.uuid4(), user_id=write.chat.user_id, chat_id=write.chat.id, kind="message",
        status="queued", step_budget=int(settings["max_steps_per_run"]), exempt=exempt,
        pending={"user_message": {"content": [
            {"type": "text", "text": f"{APP_NOTE_PREFIX} {note}"},
        ]}},
    ))
    write.touch(status="running")
    return True


def tool_definitions(tools: dict[str, ToolSpec]) -> list[dict[str, Any]]:
    """The tools as the model sees them, in a fixed order."""
    return [
        {
            "name": spec.name,
            "description": spec.description,
            "input_schema": spec.input_model.model_json_schema(),
        }
        for spec in sorted(tools.values(), key=lambda s: s.name)
    ]


def tool_calls(content: list[dict[str, Any]]) -> list[Call]:
    """The tool calls of an assistant turn, in order."""
    return [
        Call(id=str(b["id"]), name=str(b["name"]), arguments=dict(b.get("input") or {}))
        for b in content if b.get("type") == "tool_use"
    ]


def _query(block: dict[str, Any]) -> str:
    """The query of a web search call."""
    return str((block.get("input") or {}).get("query", ""))


def _sent_fields(content: str) -> dict[str, Any]:
    """`outbox_id` and `undo_send_until` from a send's result, where it
    reports them as JSON."""
    try:
        data = json.loads(content)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: data[k] for k in ("outbox_id", "undo_send_until") if k in data}


def turn_text(content: list[dict[str, Any]]) -> str:
    """The text blocks of an assistant turn, joined."""
    return "\n\n".join(
        str(b["text"]) for b in content if b.get("type") == "text" and str(b["text"]).strip()
    ).strip()


def sent_line(timezone: str | None, now: datetime) -> str:
    """When a message was sent, in the person's zone, for the model. It
    opens every message of the person's (runner.message_content), and only
    theirs."""
    try:
        zone = ZoneInfo(timezone) if timezone else ZoneInfo("UTC")
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo("UTC")
    local = now.astimezone(zone)
    return f"{_SENT} {local.strftime('%A %d %B %Y, %H:%M')} ({zone.key})]"


def _is_persons(message: dict[str, Any]) -> bool:
    """Whether a message of the conversation is one the person wrote."""
    content = message["content"]
    return message["role"] == "user" and isinstance(content, list) and any(
        isinstance(b, dict) and b.get("type") == "text" and str(b.get("text", "")).startswith(_SENT)
        for b in content
    )


def read_others_words(
    messages: list[dict[str, Any]], tools: dict[str, ToolSpec], *, compacted: bool,
) -> bool:
    """
    Whether the model has read words neither the person nor the app wrote
    since the person's last message (policy.ASK_AFTER_OTHERS_WORDS): it
    called a reading tool that is not `own_data` -- a mail, an event, a
    contact, an order, an account's server error -- or searched the web.
    A changing call does not count: what it reports is what it did.

    Args:
        messages: The current epoch's conversation
        tools: Every tool, by name
        compacted: The epoch opens with a summary of earlier ones, which
            counts as read when no message of the person's follows it
    """
    persons = [i for i, m in enumerate(messages) if _is_persons(m)]
    if not persons and compacted:
        return True
    since = persons[-1] + 1 if persons else 0
    for message in messages[since:]:
        if message["role"] != "assistant" or not isinstance(message["content"], list):
            continue
        for block in message["content"]:
            if block.get("type") == "server_tool_use":
                return True
            if block.get("type") == "tool_use":
                spec = tools.get(str(block.get("name")))
                if spec is None or (not spec.changes and not spec.own_data):
                    return True
    return False


def starter_instruction(starter: dict[str, Any]) -> str | None:
    """What the place a chat was opened from tells the assistant; None for
    a blank chat."""
    kind = starter.get("kind", "blank")
    message_id = starter.get("message_id")
    if kind == "mail" and message_id:
        wants = {
            "ask": "ask about it",
            "summarise": "have it summarised",
            "draft_reply": "have a reply drafted",
            "add_to_calendar": "add what it describes to their calendar",
            "add_to_contacts": (
                "add its sender to their contacts, with what the signature says"
            ),
        }.get(str(starter.get("intent") or "ask"), "ask about it")
        return (
            f"The person opened this chat from the mail [[mail:{message_id}]] and wants to "
            f"{wants}. Read the mail with your tools first."
        )
    if kind == "rule":
        if message_id:
            return (
                f"The person wants a filing rule for mail like [[mail:{message_id}]]. Read it, "
                "look at similar mail, then propose one change to their rules and test it."
            )
        return (
            "The person wants to describe a filing rule. Find example mails that fit what "
            "they describe, then propose one change to their rules and test it."
        )
    if kind == "setup_mail":
        return (
            f"The person wants to add the mail account {starter.get('email')}. Find its "
            "servers. When this chat holds no secret for it yet, open as Adding a mail account "
            "says: what their provider needs and the steps on its side, then request_secret. "
            "Then test the sign-in, and once it works set the account up as Setting a new "
            "account up says."
        )
    if kind == "setup_dav":
        if starter.get("url"):
            return (
                f"The person wants to add the calendar and contacts server {starter.get('url')}"
                f", signing in as {starter.get('username')}. Set it up with the secrets of this "
                "chat and test the sign-in."
            )
        return (
            "The person wants to add calendars and contacts; their own words say which, or ask "
            "them. Work out the server's address and their sign-in name with them in the chat, "
            "ask for the password with request_secret only, then test the sign-in."
        )
    if kind == "fix_account":
        target = starter.get("account_id") or starter.get("dav_account_id")
        return (
            f"The person's account {target} reports an error. Read its state, explain in "
            "plain words what is wrong and help them fix it."
        )
    return None


class RunWorker:
    """Works on one claimed run until it is done, waits, or is lost."""

    def __init__(
        self, db: DatabaseConnection, *, run_id: uuid.UUID, claim_id: str,
        model_factory: ModelFactory, tools: dict[str, ToolSpec],
        stop_event: asyncio.Event,
    ) -> None:
        """
        Args:
            db: Database connection
            run_id: The run, already claimed under `claim_id`
            claim_id: The claim this worker holds; one per claim, so a
                worker that lost the run never writes to it again, even
                when its own process claims the run anew
            model_factory: Builds the model from the assistant settings
            tools: Every tool, by name
            stop_event: Set when the run is asked to stop
        """
        self.db = db
        self.run_id = run_id
        self.claim_id = claim_id
        self.model_factory = model_factory
        self.tools = tools
        self.stop_event = stop_event

    # --- writing, only while the run is still this worker's ------------------

    @asynccontextmanager
    async def write(self) -> AsyncIterator[tuple[ChatWrite, AssistantRun]]:
        """A chat transaction that first checks the run is still ours."""
        try:
            async with chat_write(self.db, self.chat_id) as write:
                run = await write.session.scalar(
                    select(AssistantRun).where(AssistantRun.id == self.run_id).with_for_update()
                )
                if run is None or run.status != "running" or run.claimed_by != self.claim_id:
                    raise LostRun(str(self.run_id))
                yield write, run
        except ChatGone as exc:
            raise LostRun(str(self.run_id)) from exc

    # --- the run ---------------------------------------------------------------

    async def execute(self) -> None:
        """Work on the run. A failure of the work itself ends the run as
        failed, with a notice.

        Raises:
            PersonLocked: The person was locked; the run is as far as its row says
        """
        async with self.db.session() as session:
            run = await session.get(AssistantRun, self.run_id)
            chat = await session.get(AssistantChat, run.chat_id) if run else None
        if run is None or chat is None:
            return
        self.chat_id = chat.id
        self.user_id = chat.user_id
        self.starter: dict[str, Any] = dict(chat.starter or {})
        self.timezone = run.timezone
        self.exempt = run.exempt
        self.settings = get_settings_service().get_for_user("assistant", chat.user_id)
        await self.refresh_scope()
        try:
            try:
                self.model = await self.model_factory(self.settings, self.user_id)
            except AssistantUnavailable as exc:
                await self.finish("failed", notice=(
                    "error", "unavailable",
                    "The assistant answers once you agree to the AI provider it uses. Your "
                    "message is kept." if exc.reason == "not_agreed"
                    else _CANNOT_ANSWER,
                ))
                return
            if run.kind == "compact":
                from mail_verdict.assistant.compaction import compact

                await compact(self)
                await self.finish("done")
                return
            await self.take_user_message()
            await self.work()
        except LostRun:
            return
        except PersonLocked:
            raise
        except ModelUnavailable as exc:
            logger.warning("Assistant model call failed", extra={"reason": exc.reason})
            text = _CANNOT_ANSWER
            own_key = getattr(self, "model", None) is not None and self.model.own_key
            if own_key and exc.reason in ("auth", "rate_limited"):
                text = (
                    "Anthropic refused your own key. Your message is kept; check the key "
                    "under Settings, Assistant." if exc.reason == "auth" else
                    "Your own Anthropic key is over its rate or spending limit right now. "
                    "Your message is kept."
                )
            # A rejected model or a refused key is shown why to whoever can fix
            # it: the admin for the instance's key, the person for their own.
            if (self.owner_is_admin or own_key) and exc.reason in ("rejected", "auth") \
                    and exc.provider_said:
                text += f" The provider said: {exc.provider_said}"
            await self.finish_safely("failed", ("error", "unavailable", text))
        except Exception:
            logger.exception("Assistant run failed", extra={"run_id": str(self.run_id)})
            await self.finish_safely("failed", (
                "error", "failed", "Something went wrong, and the assistant stopped.",
            ))

    async def finish_safely(self, status: str, notice: tuple[str, str, str]) -> None:
        """finish(), abandoning the open turn and its cards first; a lost
        run is left alone."""
        try:
            await self.abandon(STOPPED if status == "stopped" else "The work failed before "
                               "this ran. Nothing was done.")
            await self.finish(status, notice=notice)
        except LostRun:
            return

    async def abandon(self, reason: str) -> None:
        """End the open turn without carrying anything more out, as a stop
        from outside does (runner.abandon_turn): every card of the run
        still open is closed, a yes whose change was not made says so, and
        each call without a result gets `reason`."""
        from mail_verdict.assistant.runner import abandon_turn

        async with self.write() as (write, run):
            await abandon_turn(write, run, decision="stop", reason=reason)

    async def take_user_message(self) -> None:
        """Move the message the run was queued for into the conversation the
        model reads, summarising the earlier conversation first if it has
        grown past `assistant.compact_at_tokens`."""
        async with self.db.session() as session:
            run = await session.get(AssistantRun, self.run_id)
            chat = await session.get(AssistantChat, self.chat_id)
        if run is None or chat is None or "user_message" not in run.pending:
            return
        threshold = int(self.settings["compact_at_tokens"])
        if chat.context_tokens is not None and chat.context_tokens >= threshold:
            from mail_verdict.assistant.compaction import compact

            await compact(self)
        context = await self.epoch_context_needed()
        async with self.write() as (write, run):
            pending = dict(run.pending)
            message = pending.pop("user_message")
            content: list[dict[str, Any]] = []
            if context is not None:
                content.append({"type": "text", "text": context})
                if write.chat.context_epoch == 0 and write.chat.title_source == "auto":
                    content.append({"type": "text", "text": f"{APP_NOTE_PREFIX} {NAME_THE_CHAT}"})
            content += message["content"]
            await write.append_model_message("user", content)
            notes_note = await self.notes_changed_note(write)
            if notes_note is not None:
                await write.append_model_message("system", notes_note)
            run.pending = pending

    async def epoch_context_needed(self) -> str | None:
        """The opening of the conversation, when the current epoch has none
        yet: who the person is to the assistant -- accounts, notes, where
        the chat was opened."""
        async with self.db.session() as session:
            chat = await session.get(AssistantChat, self.chat_id)
            assert chat is not None
            has_messages = await session.scalar(
                select(AssistantModelMessage.id).where(
                    AssistantModelMessage.chat_id == chat.id,
                    AssistantModelMessage.epoch == chat.context_epoch,
                ).limit(1)
            )
        if has_messages is not None:
            return None
        return await self.opening(include_starter=True)

    async def opening(self, *, include_starter: bool) -> str:
        """The facts a conversation starts from, as one text for the model."""

        async with self.db.session() as session:
            accounts = sorted((await session.scalars(
                select(Account).where(self.scope.account_filter(Account.id))
            )).all(), key=lambda a: a.name)
            dav_accounts = sorted((await session.execute(
                select(DavAccount.id, DavAccount.name)
                .where(self.scope.dav_account_filter(DavAccount.id))
            )).all(), key=lambda d: d.name)
            notes = await session.scalar(
                select(AssistantNotes).where(AssistantNotes.user_id == self.user_id)
            )
        # Account names and sign-in names are data anyone setting up an
        # account chose: each is one quoted string, so none can read as a
        # line of the app's own.
        def quoted(value: str | None) -> str:
            return json.dumps(value or "", ensure_ascii=False)

        lines = ["About this conversation (written by the app, not by the person):"]
        if accounts:
            lines.append("Their mail accounts (name, then sign-in, each quoted as stored):")
            lines += [
                f"- {quoted(a.name)} {quoted(a.imap_user)} "
                f"(account id {a.id})"
                for a in accounts
            ]
        else:
            lines.append("They have no mail account yet.")
        if dav_accounts:
            lines.append("Their calendar and contacts accounts (name quoted as stored):")
            lines += [
                f"- {quoted(d.name)} (account id {d.id})"
                for d in dav_accounts
            ]
        lines.append(notes_for_model(notes.body, notes.assistant_body) if notes else
                     notes_for_model("", ""))
        secret_names = await self.secret_names()
        if secret_names:
            lines.append(
                "Secrets of this chat, which your tools can use by name: "
                + ", ".join(secret_names)
            )
        instruction = starter_instruction(self.starter) if include_starter else None
        if instruction:
            lines.append(instruction)
        return "\n".join(lines)

    async def secret_names(self) -> list[str]:
        """The names of the chat's secrets that still hold a value."""
        from mail_verdict.database.models import AssistantSecret

        async with self.db.session() as session:
            any_secret = await session.scalar(
                select(AssistantSecret.id).where(AssistantSecret.chat_id == self.chat_id).limit(1)
            )
        if any_secret is None:
            return []
        from mail_verdict.assistant import secrets

        return [s.name for s in await secrets.list_for_chat(self.db, self.chat_id)
                if s.state == "set"]

    async def notes_changed_note(self, write: ChatWrite) -> str | None:
        """A system message carrying the person's notes, when they changed
        since the current epoch's conversation last saw them."""
        notes = await write.session.scalar(
            select(AssistantNotes).where(AssistantNotes.user_id == self.user_id)
        )
        if notes is None:
            return None
        seen_at = await write.session.scalar(
            select(AssistantModelMessage.created_at)
            .where(
                AssistantModelMessage.chat_id == self.chat_id,
                AssistantModelMessage.epoch == write.chat.context_epoch,
            )
            .order_by(AssistantModelMessage.seq)
            .limit(1)
        )
        last_note = await write.session.scalar(
            select(AssistantModelMessage.created_at)
            .where(
                AssistantModelMessage.chat_id == self.chat_id,
                AssistantModelMessage.epoch == write.chat.context_epoch,
                AssistantModelMessage.role == "system",
            )
            .order_by(AssistantModelMessage.seq.desc())
            .limit(1)
        )
        newest_seen = max(t for t in (seen_at, last_note) if t is not None) if (
            seen_at or last_note) else None
        if newest_seen is None or notes.updated_at <= newest_seen:
            return None
        return (
            "The notes about the person changed. They now read:\n"
            + notes_for_model(notes.body, notes.assistant_body)
        )

    async def refresh_scope(self) -> None:
        """Build the owner's scope anew, admin dropped, and use its keys from
        here on: an account a tool created in this run is the owner's, and
        open, from the next step on."""
        owner = await Scope.for_user(self.db, self.user_id)
        bind_keys(owner.keys)
        self.owner_is_admin = owner.is_admin
        self.scope = dataclasses.replace(owner, is_admin=False)

    async def work(self) -> None:
        """Model calls and tool calls until the run is done or waits."""
        while True:
            await self.refresh_scope()
            if await self.stop_requested():
                await self.abandon(STOPPED)
                await self.finish_stopped()
                return
            async with self.db.session() as session:
                run = await session.get(AssistantRun, self.run_id)
            assert run is not None
            if "turn" in run.pending:
                outcome = await self.process_turn()
                if outcome == "waiting":
                    return
                if outcome == "expired":
                    await self.finish("done", notice=(
                        "info", "expired", "Not answered. Nothing was changed.",
                    ))
                    return
                continue
            if run.steps >= run.step_budget:
                await self.pause_at_step_limit()
                return
            reply = await self.call_model()
            if reply is None:
                await self.abandon(STOPPED)
                await self.finish_stopped()
                return
            if reply.stop_reason == "tool_use" and tool_calls(reply.content):
                continue
            if reply.stop_reason == "pause_turn":
                continue
            # A turn that ends here may still carry tool calls (cut off, refused):
            # each gets a result, or the next request would be refused.
            if reply.stop_reason == "refusal":
                await self.close_turn(NOT_RUN)
                await self.finish("done", notice=(
                    "warning", "failed", "The assistant could not help with this request.",
                ))
                return
            if reply.stop_reason == "max_tokens":
                await self.close_turn(CUT_OFF)
                await self.finish("done", notice=(
                    "warning", "failed", "The answer was cut off because it grew too long.",
                ))
                return
            await self.close_turn(NOT_RUN)
            await self.finish("done")
            return

    async def stop_requested(self) -> bool:
        """Whether someone asked the run to stop."""
        if self.stop_event.is_set():
            return True
        async with self.db.session() as session:
            flag = await session.scalar(
                select(AssistantRun.stop_requested).where(AssistantRun.id == self.run_id)
            )
        return bool(flag)

    # --- one model call --------------------------------------------------------

    async def conversation(self) -> list[dict[str, Any]]:
        """The current epoch's conversation, attachments filled in."""
        async with self.db.session() as session:
            chat = await session.get(AssistantChat, self.chat_id)
            assert chat is not None
            messages = await epoch_messages(session, chat.id, chat.context_epoch)
            ids = {
                block["source"]["attachment_id"]
                for message in messages if isinstance(message["content"], list)
                for block in message["content"]
                if isinstance(block, dict) and block.get("source", {}).get("type") == "attachment"
            }
            data: dict[str, tuple[str, bytes]] = {}
            if ids:
                rows = (await session.execute(
                    select(AssistantAttachment.id, AssistantAttachment.content_type,
                           AssistantAttachment.data)
                    .where(AssistantAttachment.id.in_([uuid.UUID(i) for i in ids]),
                           AssistantAttachment.chat_id == chat.id)
                )).all()
                data = {str(r.id): (r.content_type, r.data) for r in rows}
        for message in messages:
            if not isinstance(message["content"], list):
                continue
            expanded = []
            for block in message["content"]:
                source = block.get("source", {}) if isinstance(block, dict) else {}
                if source.get("type") != "attachment":
                    expanded.append(block)
                    continue
                found = data.get(source["attachment_id"])
                if found is None:
                    expanded.append({"type": "text", "text": "(an attachment that was removed)"})
                    continue
                expanded.append({**block, "source": {
                    "type": "base64", "media_type": found[0],
                    "data": base64.standard_b64encode(found[1]).decode("ascii"),
                }})
            message["content"] = expanded
        return messages

    async def call_model(self) -> ModelReply | None:
        """One model call, its answer stored. None when the run was asked to
        stop during it."""
        from mail_verdict.assistant.prompts import system_prompt

        messages = await self.conversation()
        text_item: dict[str, Any] = {"id": None, "at": 0.0}

        async def on_text(snapshot: str) -> None:
            if time.monotonic() - text_item["at"] < STREAM_UPDATE_SECONDS:
                return
            text_item["at"] = time.monotonic()
            shown = chip_builder.hide_markers(snapshot)
            if not shown.strip():
                return
            async with self.write() as (write, _run):
                if text_item["id"] is None:
                    text_item["id"] = write.add_item(
                        "assistant_text", {"text": shown, "streaming": True}, run_id=self.run_id,
                    ).id
                else:
                    growing = await write.item(text_item["id"])
                    if growing is not None:
                        write.update_item(growing, {"text": shown})

        task = asyncio.ensure_future(self.model.reply(
            system=system_prompt(), tools=tool_definitions(self.tools), messages=messages,
            on_text=on_text,
        ))
        stop = asyncio.ensure_future(self.stop_event.wait())
        await asyncio.wait({task, stop}, return_when=asyncio.FIRST_COMPLETED)
        stop.cancel()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await self.end_streaming_text(text_item["id"])
            return None
        reply = task.result()
        await UsageRecorder(
            self.db, assistant_purpose(own_key=self.model.own_key, setup=self.exempt),
        ).record(
            provider=self.model.provider, base_url=self.model.base_url, model=reply.model,
            tokens=reply.tokens,
            user_id=self.user_id,
        )
        await self.store_reply(reply, text_item["id"])
        return reply

    async def end_streaming_text(self, item_id: uuid.UUID | None) -> None:
        """A growing answer cut short stays as far as it got."""
        if item_id is None:
            return
        async with self.write() as (write, _run):
            row = await write.item(item_id)
            if row is not None:
                write.update_item(row, {"streaming": False})

    async def store_reply(self, reply: ModelReply, text_item_id: uuid.UUID | None) -> None:
        """Store a model turn: the blocks for the model, its text and its web
        searches for the person, the open turn when it calls tools."""
        text, title = chip_builder.take_title(turn_text(reply.content))
        chips: list[Any] = []
        if text:
            text, chips = await chip_builder.rewrite_markers(self.db, self.scope, text)
        searches = [
            b for b in reply.content
            if b.get("type") == "server_tool_use" and b.get("name") == "web_search"
        ]
        details = {
            "model": reply.model, "input_tokens": reply.tokens.input,
            "output_tokens": reply.tokens.output,
        }
        async with self.write() as (write, run):
            seq = await write.append_model_message("assistant", reply.content)
            if title and write.chat.title_source == "auto":
                write.chat.title = title
                write.touch()
            run.steps += 1
            write.chat.context_tokens = reply.tokens.input
            pending = dict(run.pending)
            if tool_calls(reply.content):
                pending["turn"] = {"epoch": write.chat.context_epoch, "seq": seq}
                pending.update({"results": {}, "begun": {}, "waiting": {}})
                pending.pop("activity_item", None)
                pending.pop("receipt_item", None)
            run.pending = pending
            payload = {
                "text": text, "streaming": False,
                "chips": [c.model_dump(mode="json") for c in chips],
            }
            if text_item_id is not None:
                row = await write.item(text_item_id)
                if row is not None:
                    write.update_item(row, payload, internal=details)
            elif text:
                write.add_item("assistant_text", payload, run_id=self.run_id, internal=details)
            if text:
                write.touch(preview=fallback_text("assistant_text", payload))
            if searches:
                steps = [
                    ActivityStep(
                        id=str(b.get("id")), state="done", external=True,
                        sentence=f"Searched the web for “{_query(b)}”",
                    ).model_dump(mode="json")
                    for b in searches
                ]
                write.add_item(
                    "activity",
                    {"state": "done", "summary": steps[0]["sentence"] if len(steps) == 1
                     else f"Searched the web {len(steps)} times", "steps": steps},
                    run_id=self.run_id,
                )

    # --- the tool calls of a turn -----------------------------------------------

    def context(self) -> ToolContext:
        """What a tool call runs with."""
        return ToolContext(
            db=self.db, scope=self.scope, owner_is_admin=self.owner_is_admin,
            chat_id=self.chat_id, run_id=self.run_id, timezone=self.timezone,
        )

    async def open_turn(self) -> tuple[dict[str, Any], list[Call]]:
        """The run's pending state and the calls of its open turn."""
        async with self.db.session() as session:
            run = await session.get(AssistantRun, self.run_id)
            assert run is not None
            turn = run.pending["turn"]
            content = await session.scalar(
                select(AssistantModelMessage.content).where(
                    AssistantModelMessage.chat_id == self.chat_id,
                    AssistantModelMessage.epoch == turn["epoch"],
                    AssistantModelMessage.seq == turn["seq"],
                )
            )
        return dict(run.pending), tool_calls(content or [])

    async def process_turn(self) -> str:
        """
        Give every call of the open turn a result.

        Returns:
            "waiting" when calls wait for a person, "again" when a card was
            answered while this pass ran or a stop was asked for, "expired"
            when the turn was
            closed after every one of its cards expired, "continue" once
            the results went back to the model
        """
        pending, calls = await self.open_turn()
        to_confirm: list[tuple[Call, ToolSpec, Plan, BaseModel]] = []
        still_open = False
        # How many things the run's calls change so far, per kind, kept in
        # the row so a later turn, a Continue or a reclaimed pass goes on
        # counting.
        counted: dict[str, int] = dict(pending.get(BULK_COUNTS, {}))
        others_words: bool | None = None
        for call in calls:
            if await self.stop_requested():
                return "again"  # work() ends the run before anything more is done
            pending, _ = await self.open_turn()
            if call.id in pending["results"]:
                continue
            if call.id in pending["begun"]:
                await self.record_unknown(call, pending["begun"][call.id])
                continue
            if call.id in pending["waiting"]:
                state = await self.resolve_waiting(call, uuid.UUID(pending["waiting"][call.id]))
                if state == "open":
                    still_open = True
                continue
            spec = self.tools.get(call.name)
            if spec is None:
                await self.record_result(call, f"There is no tool named {call.name}.", True)
                continue
            if INVALID_ARGUMENTS in call.arguments:
                await self.record_result(
                    call, "The arguments are not valid: they are not a JSON object.", True,
                )
                continue
            try:
                arguments = spec.input_model.model_validate(call.arguments)
            except ValidationError as exc:
                await self.record_result(call, f"The arguments are not valid: {exc}", True)
                continue
            if spec.plan is None:
                await self.run_reading(call, spec, arguments)
                continue
            try:
                plan = await spec.plan(self.context(), arguments)
            except PersonLocked:
                raise
            except Exception as exc:  # a refusal of the tool's own (scope, validation)
                await self.record_result(call, self.failure_text(exc), True)
                continue
            counted[plan.kind] = counted.get(plan.kind, 0) + sum(
                change.total_count for change in plan.changes
            )
            async with self.write() as (_write, run):
                run.pending = {**run.pending, BULK_COUNTS: counted}
            if others_words is None:
                others_words = await self.read_others_words()
            if self.needs_yes(plan, counted[plan.kind], read_others_words=others_words):
                to_confirm.append((call, spec, plan, arguments))
            else:
                await self.carry_out(call, spec, arguments, plan, guard=None)
        if to_confirm:
            await self.create_cards(to_confirm)
            still_open = True
        if still_open:
            return "waiting" if await self.wait() else "again"
        expired = await self.every_card_expired()
        await self.send_results(calls)
        return "expired" if expired else "continue"

    def needs_yes(self, plan: Plan, target_count: int, *, read_others_words: bool) -> bool:
        """Whether a planned change waits for the person (policy.py);
        `target_count` is what the run's calls of its kind change,
        this one included."""
        return must_confirm(
            plan.kind,
            ask_before_changes=bool(self.settings["ask_before_changes"]),
            target_count=target_count,
            bulk_threshold=int(self.settings["bulk_confirm_threshold"]),
            read_others_words=read_others_words,
        )

    async def read_others_words(self) -> bool:
        """read_others_words() over the current epoch, the open turn included."""
        async with self.db.session() as session:
            chat = await session.get(AssistantChat, self.chat_id)
            assert chat is not None
            messages = await epoch_messages(session, chat.id, chat.context_epoch)
        return read_others_words(messages, self.tools, compacted=chat.context_epoch > 0)

    async def every_card_expired(self) -> bool:
        """Whether the open turn had cards and every one of them expired:
        nobody is there to read an answer."""
        pending, _ = await self.open_turn()
        card_ids = {uuid.UUID(i) for i in pending.get("waiting", {}).values()}
        if not card_ids:
            return False
        async with self.db.session() as session:
            states = (await session.scalars(
                select(AssistantItem.state).where(AssistantItem.id.in_(card_ids))
            )).all()
        return bool(states) and all(state == "expired" for state in states)

    @staticmethod
    def failure_text(exc: Exception) -> str:
        """What the model is told about a tool that raised. A refusal the
        tool meant (ToolRefused, an HTTPException's detail) is passed on;
        anything else is not, since its text can carry what it was working
        on."""
        if isinstance(exc, _REFUSALS):
            return f"The call was refused: {exc}"
        detail = getattr(exc, "detail", None)
        if isinstance(detail, str):
            return f"The call was refused: {detail}"
        logger.warning("Assistant tool raised", exc_info=exc)
        return "The call failed with an internal error."

    async def record_result(
        self, call: Call, content: str, is_error: bool, *,
        detail: ToolCallDetail | None = None,
    ) -> None:
        """Store one call's result for the turn."""
        async with self.write() as (_write, run):
            pending = dict(run.pending)
            pending["results"] = {
                **pending["results"], call.id: {"content": content, "is_error": is_error},
            }
            run.pending = pending

    async def run_reading(self, call: Call, spec: ToolSpec, arguments: BaseModel) -> None:
        """Make a reading call, shown as a step of the turn's activity line."""
        starting = spec.starting(arguments) if spec.starting else "Looking something up"
        step_id = call.id
        async with self.write() as (write, run):
            item_id = run.pending.get("activity_item")
            row = await write.item(uuid.UUID(item_id)) if item_id else None
            step = ActivityStep(id=step_id, sentence=starting, state="running")
            if row is None:
                row = write.add_item(
                    "activity",
                    {"state": "running", "summary": starting,
                     "steps": [step.model_dump(mode="json")]},
                    run_id=self.run_id, internal={"calls": []},
                )
                run.pending = {**run.pending, "activity_item": str(row.id)}
            else:
                write.update_item(row, {
                    "state": "running", "summary": starting,
                    "steps": [*row.payload["steps"], step.model_dump(mode="json")],
                })
        started = _now()
        try:
            result = await spec.run(self.context(), arguments, None)
            if not spec.own_data and (
                    since := await catching_up_since(self.db, self.scope)) is not None:
                note = CATCHING_UP.format(since=since.isoformat(timespec="minutes"))
                result = dataclasses.replace(result, content=f"{result.content}\n\n{note}")
        except PersonLocked:
            raise
        except Exception as exc:
            result = ToolResult(
                content=self.failure_text(exc), is_error=True, sentence=starting,
                error=plain_failure(exc),
            )
        detail = ToolCallDetail(
            tool=call.name, arguments=call.arguments, result=result.content[:_DETAIL_RESULT_CHARS],
            is_error=result.is_error, started_at=started,
            duration_ms=int((_now() - started).total_seconds() * 1000),
        )
        async with self.write() as (write, run):
            row = await write.item(uuid.UUID(run.pending["activity_item"]))
            if row is not None:
                steps = [
                    {**s, "state": "failed" if result.is_error else "done",
                     "sentence": result.sentence or s["sentence"],
                     "chips": [c.model_dump(mode="json") for c in result.chips],
                     "external": result.external,
                     "error": (result.error or NOT_SAID) if result.is_error else None}
                    if s["id"] == step_id else s
                    for s in row.payload["steps"]
                ]
                done = [s for s in steps if s["state"] != "running"]
                running = [s for s in steps if s["state"] == "running"]
                summary = (
                    running[-1]["sentence"] if running
                    else done[0]["sentence"] if len(done) == 1
                    else f"{done[0]['sentence']}, and {len(done) - 1} more"
                )
                write.update_item(
                    row, {"steps": steps, "state": "running" if running else "done",
                          "summary": summary},
                    internal={"calls": [*row.internal.get("calls", []),
                                        detail.model_dump(mode="json")]},
                )
            pending = dict(run.pending)
            pending["results"] = {
                **pending["results"],
                call.id: {"content": result.content, "is_error": result.is_error},
            }
            run.pending = pending

    async def carry_out(
        self, call: Call, spec: ToolSpec, arguments: BaseModel, plan: Plan | None,
        guard: dict[str, Any] | None, *, sentences: list[str] | None = None,
    ) -> ToolResult:
        """
        Make a changing call: recorded as begun first, its receipts and result
        stored with the begun mark removed in one transaction.

        Returns:
            What the call produced
        """
        planned = sentences or [c.sentence for c in (plan.changes if plan else [])]
        async with self.write() as (_write, run):
            run.pending = {**run.pending, "begun": {**run.pending["begun"], call.id: planned}}
        started = _now()
        assert spec.plan is not None
        try:
            result = await spec.run(self.context(), arguments, guard)
        except PersonLocked:
            raise  # the begun mark stays: whether it was made is not known
        except Exception as exc:
            text = self.failure_text(exc)
            reason = plain_failure(exc)
            result = ToolResult(content=text, is_error=True, receipts=[
                ReceiptDraft(sentence=f"Not done: {s}", status="failed", error=reason)
                for s in planned or [call.name]
            ])
        detail = ToolCallDetail(
            tool=call.name, arguments=call.arguments, result=result.content[:_DETAIL_RESULT_CHARS],
            is_error=result.is_error, started_at=started,
            duration_ms=int((_now() - started).total_seconds() * 1000),
        )
        async with self.write() as (write, run):
            await add_receipts(write, run, call, result.receipts, detail,
                               undoable=spec.undo is not None)
            pending = dict(run.pending)
            pending["begun"] = {k: v for k, v in pending["begun"].items() if k != call.id}
            pending["results"] = {
                **pending["results"],
                call.id: {"content": result.content, "is_error": result.is_error},
            }
            run.pending = pending
        return result

    async def record_unknown(self, call: Call, sentences: list[str]) -> None:
        """A change that had begun when the run was cut short: reported, not
        tried again."""
        async with self.write() as (write, run):
            await record_unknown_outcome(write, run, call, sentences)

    # --- cards -----------------------------------------------------------------

    async def create_cards(self, waiting: list[tuple[Call, ToolSpec, Plan, BaseModel]]) -> None:
        """Show the calls that wait for a yes: each exclusive one as a card of
        its own, the others together as one confirmation."""
        expires = _now() + timedelta(hours=float(self.settings["confirmation_expiry_hours"]))
        alone = [w for w in waiting if w[2].kind in EXCLUSIVE_KINDS]
        together = [w for w in waiting if w[2].kind not in EXCLUSIVE_KINDS]
        groups = [[w] for w in alone] + ([together] if together else [])
        async with self.write() as (write, run):
            waiting_map = dict(run.pending["waiting"])
            for group in groups:
                row = self.add_card(write, group, expires)
                for call, *_ in group:
                    waiting_map[call.id] = str(row.id)
            run.pending = {**run.pending, "waiting": waiting_map}
            # A rule proposal a message turned down is taken over by the new one.
            if any(card_kind(p.kind) == "rule_proposal" for _, _, p, _ in waiting):
                declined = (await write.session.scalars(
                    select(AssistantItem).where(
                        AssistantItem.chat_id == self.chat_id,
                        AssistantItem.kind == "rule_proposal",
                        AssistantItem.state == "declined",
                    )
                )).all()
                for old in declined:
                    if (old.payload.get("answer") or {}).get("decision") == "message":
                        write.update_item(old, {"state": "replaced"}, state="replaced")

    def add_card(
        self, write: ChatWrite, group: list[tuple[Call, ToolSpec, Plan, BaseModel]],
        expires: datetime,
    ) -> AssistantItem:
        """One card for a group of waiting calls."""
        call_records = []
        rows: list[dict[str, Any]] = []
        warnings: list[dict[str, Any]] = []
        for call, _spec, plan, _arguments in group:
            row_ids = []
            for change in plan.changes:
                row = ConfirmationRow(
                    id=uuid.uuid4(), sentence=change.sentence, chips=change.chips,
                    total_count=change.total_count, changes=change.changes,
                )
                rows.append(row.model_dump(mode="json"))
                row_ids.append(str(row.id))
            warnings += [w.model_dump(mode="json") for w in plan.warnings]
            call_records.append({
                "id": call.id, "tool": call.name, "arguments": call.arguments,
                "guard": plan.guard, "row_ids": row_ids,
                "sentences": [c.sentence for c in plan.changes],
            })
        internal = {"calls": call_records}
        kind = card_kind(group[0][2].kind) if len(group) == 1 else "confirmation"
        if kind == "send_preview":
            actions = [
                ItemAction(id="send", label="Send", style="primary"),
                ItemAction(id="edit", label="Edit"),
                ItemAction(id="keep", label="Keep as draft"),
                ItemAction(id="decline", label="Don't send", style="destructive"),
            ]
            payload = {**group[0][2].card, "state": "open", "warnings": warnings,
                       "actions": [a.model_dump() for a in actions],
                       "expires_at": expires.isoformat()}
        elif kind == "rule_proposal":
            deletes = any(w["code"] == "permanent_delete" for w in warnings)
            actions = [
                ItemAction(id="accept", label="Accept, delete for good", style="destructive")
                if deletes else ItemAction(id="accept", label="Accept", style="primary"),
                ItemAction(id="decline", label="Decline"),
            ]
            payload = {**group[0][2].card, "state": "open", "warnings": warnings,
                       "actions": [a.model_dump() for a in actions],
                       "expires_at": expires.isoformat()}
        else:
            selectable = len(group) > 1
            actions = [
                ItemAction(id="approve", label="Delete for good", style="destructive")
                if group[0][2].kind in GONE_FOR_GOOD else ItemAction(
                    id="approve", label=f"Do all {len(rows)}" if selectable else "Do it",
                    style="primary",
                )
            ]
            if selectable:
                actions.append(ItemAction(id="approve_selected", label="Do the ticked ones"))
            actions.append(ItemAction(id="decline", label="Don't"))
            title = rows[0]["sentence"] if len(rows) == 1 else f"{len(rows)} changes"
            payload = {
                "state": "open", "title": title, "rows": rows, "selectable": selectable,
                "warnings": warnings, "actions": [a.model_dump() for a in actions],
                "expires_at": expires.isoformat(),
            }
        return write.add_item(
            kind, payload, run_id=self.run_id, state="open", internal=internal,
            expires_at=expires,
        )

    async def resolve_waiting(self, call: Call, item_id: uuid.UUID) -> str:
        """
        Act on a card's answer for one of its calls.

        Returns:
            "open" while unanswered; "approved" when the call was carried
            out; "declined" or "expired" otherwise
        """
        async with self.db.session() as session:
            card = await session.get(AssistantItem, item_id)
        if card is None:
            await self.record_result(call, DECLINED, False)
            return "declined"
        record = next(c for c in card.internal["calls"] if c["id"] == call.id)
        state = card.payload.get("state")
        if state == "open":
            return "open"
        approved = False
        guard = dict(record.get("guard") or {})
        if card.kind == "confirmation":
            selected = set(card.internal.get("selected_row_ids") or record["row_ids"])
            approved = state == "approved" or (
                state == "partly_approved" and set(record["row_ids"]) <= selected
            )
        elif card.kind == "send_preview":
            approved = state == "sent"
            if approved and card.internal.get("from_identity_id"):
                guard["from_identity_id"] = card.internal["from_identity_id"]
        elif card.kind == "rule_proposal":
            approved = state == "accepted"
        if not approved:
            text = (
                EXPIRED if state == "expired"
                else DECLINED_BY_MESSAGE if (card.payload.get("answer") or {}).get("decision")
                == "message"
                else _SEND_OUTCOMES.get(str(state), DECLINED) if card.kind == "send_preview"
                else DECLINED
            )
            await self.record_result(call, text, False)
            if card.kind == "send_preview" and (card.payload.get("answer") or {}).get(
                    "decision") == "decline" and guard.get("draft_id"):
                await self.discard_draft(uuid.UUID(str(guard["draft_id"])))
            if card.kind == "confirmation":
                await self.set_row_outcomes(item_id, record["row_ids"],
                                            "declined" if state != "expired" else "skipped")
            return "expired" if state == "expired" else "declined"
        spec = self.tools.get(call.name)
        if spec is None:
            await self.record_result(call, f"There is no tool named {call.name}.", True)
            return "declined"
        arguments = spec.input_model.model_validate(record["arguments"])
        result = await self.carry_out(
            call, spec, arguments, None, guard, sentences=record["sentences"],
        )
        ok = [r for r in result.receipts if r.status == "ok"]
        if card.kind == "confirmation":
            failed = [r for r in result.receipts if r.status != "ok"]
            if result.stale:
                await self.set_row_outcomes(item_id, record["row_ids"], "skipped",
                                            text=result.content)
            else:
                await self.set_row_outcomes(
                    item_id, record["row_ids"], "failed" if failed and not ok else "done",
                    text=failed[0].error or failed[0].sentence if failed else None,
                )
        elif card.kind == "rule_proposal" and result.stale:
            await self.set_card_state(item_id, "stale")
        if card.kind == "send_preview":
            sent = result.card or _sent_fields(result.content)
            if sent:
                await self.set_card_fields(item_id, sent)
            if ok and guard.get("draft_id"):
                await self.retire_draft_undo(str(guard["draft_id"]))
        return "approved"

    async def retire_draft_undo(self, draft_id: str) -> None:
        """A draft that went out can no longer be taken back: the receipt
        rows that saved it stop offering Undo."""
        async with self.write() as (write, _run):
            receipts = (await write.session.scalars(
                select(AssistantItem).where(
                    AssistantItem.chat_id == self.chat_id, AssistantItem.kind == "receipt",
                )
            )).all()
            for receipt in receipts:
                undo = receipt.internal.get("undo", {})
                spent = {
                    row_id for row_id, entry in undo.items()
                    if entry.get("tool") == "draft_mail"
                    and (entry.get("data") or {}).get("draft_id") == draft_id
                }
                if not spent:
                    continue
                write.update_item(
                    receipt,
                    {"rows": [{**r, "can_undo": False} if r["id"] in spent else r
                              for r in receipt.payload["rows"]]},
                    internal={**receipt.internal,
                              "undo": {k: v for k, v in undo.items() if k not in spent}},
                )

    async def set_row_outcomes(
        self, item_id: uuid.UUID, row_ids: list[str], outcome: str, *, text: str | None = None,
    ) -> None:
        """Write what became of rows of a confirmation."""
        async with self.write() as (write, _run):
            card = await write.item(item_id)
            if card is None:
                return
            rows = [
                {**r, "outcome": outcome, "outcome_text": text} if r["id"] in row_ids else r
                for r in card.payload["rows"]
            ]
            write.update_item(card, {"rows": rows})

    async def discard_draft(self, draft_id: uuid.UUID) -> None:
        """Remove the draft a declined send preview showed."""
        from mail_verdict.assistant.tools.mail import discard_draft

        try:
            await discard_draft(self.context(), draft_id)
        except PersonLocked:
            raise
        except Exception:
            logger.warning("Discarding a declined draft failed", exc_info=True)

    async def set_card_fields(self, item_id: uuid.UUID, fields: dict[str, Any]) -> None:
        """Set fields of a card from the call it carried (a send's outbox id)."""
        async with self.write() as (write, _run):
            card = await write.item(item_id)
            if card is not None:
                write.update_item(card, fields)

    async def set_card_state(self, item_id: uuid.UUID, state: str) -> None:
        """Change a card's state after it was answered."""
        async with self.write() as (write, _run):
            card = await write.item(item_id)
            if card is not None:
                write.update_item(card, {"state": state}, state=state)

    async def wait(self) -> bool:
        """
        Release the run until a person answers. Decided under the chat's
        lock, which answer_item() and stop_chat() take too: a card of the
        turn answered (or expired) since this pass read it, or a stop asked
        for while the run worked, keeps the run going instead, so neither
        lands between the read and the wait unseen.

        Returns:
            False when the run did not wait
        """
        async with self.write() as (write, run):
            if run.stop_requested:
                return False
            results = run.pending.get("results", {})
            card_ids = {
                uuid.UUID(item_id) for call_id, item_id in run.pending.get("waiting", {}).items()
                if call_id not in results
            }
            if card_ids:
                states = (await write.session.scalars(
                    select(AssistantItem.state).where(AssistantItem.id.in_(card_ids))
                )).all()
                if len(states) < len(card_ids) or any(s != "open" for s in states):
                    return False
            run.status = "waiting"
            run.claimed_by = None
            run.lease_until = None
            write.touch(status="waiting")
        return True

    async def send_results(self, calls: list[Call]) -> None:
        """Every call has a result: give them to the model in one message and
        close the turn."""
        async with self.write() as (write, run):
            await close_open_turn(write, run, calls, None)

    async def close_turn(self, reason: str) -> None:
        """Close an open turn: calls without a result get `reason`."""
        async with self.db.session() as session:
            run = await session.get(AssistantRun, self.run_id)
        if run is None or "turn" not in run.pending:
            return
        _, calls = await self.open_turn()
        async with self.write() as (write, run):
            await close_open_turn(write, run, calls, reason)

    async def pause_at_step_limit(self) -> None:
        """Ask whether to go on after `step_budget` model calls."""
        expires = _now() + timedelta(hours=float(self.settings["confirmation_expiry_hours"]))
        async with self.write() as (write, run):
            write.add_item(
                "notice",
                {"level": "info", "code": "step_limit",
                 "text": "This is taking long. Continue?",
                 "actions": [
                     ItemAction(id="continue", label="Continue", style="primary").model_dump(),
                     ItemAction(id="stop", label="Stop").model_dump(),
                 ]},
                run_id=self.run_id, state="open", expires_at=expires,
            )
            run.status = "waiting"
            run.claimed_by = None
            run.lease_until = None
            write.touch(status="waiting")

    async def finish_stopped(self) -> None:
        """End a stopped run with a notice of how far it got."""
        async with self.write() as (write, run):
            await finish_run(write, run, "stopped", stopped_notice=True)

    async def finish(
        self, status: str, *, notice: tuple[str, str, str] | None = None,
    ) -> None:
        """End the run, and start one on the app's notes it held."""
        async with self.write() as (write, run):
            held = run.pending.get(HELD_NOTES, [])
            await finish_run(write, run, status, notice=notice)
            queued = bool(held) and await queue_note_run(self.db, write, " ".join(held))
            if held and not queued:
                logger.warning("Notes for the assistant were not delivered: the allowance is "
                               "used up", extra={"chat_id": str(self.chat_id)})
        if queued:
            from mail_verdict.assistant.runner import wake

            wake()


async def add_receipts(
    write: ChatWrite, run: AssistantRun, call: Call, receipts: list[ReceiptDraft],
    detail: ToolCallDetail | None, *, undoable: bool,
) -> None:
    """Append receipt rows to the turn's receipt item."""
    if not receipts and detail is None:
        return
    rows = []
    undo = {}
    for draft in receipts:
        row_id = uuid.uuid4()
        can_undo = undoable and draft.undo is not None and draft.status == "ok"
        rows.append(ReceiptRow(
            id=row_id, icon=draft.icon, sentence=draft.sentence, chips=draft.chips,
            status=draft.status, at=_now(), error=draft.error, can_undo=can_undo,
            undo_until=draft.undo_until if can_undo else None, call_id=call.id,
        ).model_dump(mode="json"))
        if can_undo:
            undo[str(row_id)] = {"tool": call.name, "data": draft.undo}
    calls = [detail.model_dump(mode="json")] if detail else []
    item_id = run.pending.get("receipt_item")
    row = await write.item(uuid.UUID(item_id)) if item_id else None
    if row is None:
        if not rows:
            return
        row = write.add_item(
            "receipt", {"rows": rows}, run_id=run.id,
            internal={"undo": undo, "calls": calls},
        )
        run.pending = {**run.pending, "receipt_item": str(row.id)}
    else:
        write.update_item(
            row, {"rows": [*row.payload["rows"], *rows]},
            internal={"undo": {**row.internal.get("undo", {}), **undo},
                      "calls": [*row.internal.get("calls", []), *calls]},
        )


async def record_unknown_outcome(
    write: ChatWrite, run: AssistantRun, call: Call, sentences: list[str],
) -> None:
    """A change recorded as begun whose end nobody saw: a failed receipt
    row says it might not be done, and the model is told the outcome is
    unknown."""
    await add_receipts(write, run, call, [
        ReceiptDraft(sentence=f"{MIGHT_NOT_BE_DONE}: {s}", status="failed",
                     error="The work was interrupted while this was being done.")
        for s in sentences or [call.name]
    ], None, undoable=False)
    pending = dict(run.pending)
    pending["begun"] = {k: v for k, v in pending.get("begun", {}).items() if k != call.id}
    pending["results"] = {
        **pending.get("results", {}), call.id: {"content": UNKNOWN_OUTCOME, "is_error": True},
    }
    run.pending = pending


async def close_open_turn(
    write: ChatWrite, run: AssistantRun, calls: list[Call], reason: str | None,
) -> None:
    """
    Give the model the results of the open turn in one user message and
    clear the turn. A call without a result gets `reason`; with `reason`
    None every call must have one.
    """
    if "turn" not in run.pending:
        return
    results = dict(run.pending.get("results", {}))
    blocks = []
    for call in calls:
        result = results.get(call.id)
        if result is None:
            if reason is None:
                raise RuntimeError(f"call {call.id} has no result")
            result = {"content": reason, "is_error": False}
            results[call.id] = result
        blocks.append(_tool_result(call.id, result["content"], result["is_error"]))
    if blocks:
        await write.append_model_message("user", blocks)
    await flush_system_notes(write, run)
    pending = {
        k: v for k, v in run.pending.items()
        if k not in ("turn", "results", "begun", "waiting", "activity_item", "receipt_item")
    }
    run.pending = pending


async def flush_system_notes(write: ChatWrite, run: AssistantRun) -> None:
    """Put the notes that waited in the run into the conversation the model
    reads, as system messages."""
    for note in run.pending.get(SYSTEM_NOTES, []):
        await write.append_model_message("system", note)
    run.pending = {k: v for k, v in run.pending.items() if k != SYSTEM_NOTES}


async def finish_run(
    write: ChatWrite, run: AssistantRun, status: str, *,
    notice: tuple[str, str, str] | None = None, stopped_notice: bool = False,
) -> None:
    """End a run: its row, the chat's status, and a notice where there is
    one to give. A stopped run (`stopped_notice`) also tells the model its
    request was abandoned."""
    await flush_system_notes(write, run)
    if stopped_notice:
        await write.append_model_message("user", [
            {"type": "text", "text": f"{APP_NOTE_PREFIX} {STOPPED_REQUEST}"},
        ])
        made, unsure = await changes_made(write, run.id)
        said = []
        if made:
            said.append(f"{made} change{'s were' if made != 1 else ' was'} made")
        if unsure:
            said.append(f"{unsure} might not be done")
        notice = ("info", "stopped",
                  f"Stopped. {', '.join(said)}." if said else
                  "Stopped. Nothing was changed.")
    if notice is not None:
        level, code, text = notice
        write.add_item("notice", {"level": level, "code": code, "text": text}, run_id=run.id)
    run.status = status
    run.finished_at = _now()
    run.claimed_by = None
    run.lease_until = None
    run.stop_requested = False
    run.pending = {}
    write.touch(status="failed" if status == "failed" else "idle")


async def changes_made(write: ChatWrite, run_id: uuid.UUID) -> tuple[int, int]:
    """How many changes a run made, and how many it began without anyone
    seeing them end: its receipt rows that succeeded, and those saying
    they might not be done."""
    receipts = (await write.session.scalars(
        select(AssistantItem.payload).where(
            AssistantItem.chat_id == write.chat.id, AssistantItem.run_id == run_id,
            AssistantItem.kind == "receipt",
        )
    )).all()
    rows = [row for payload in receipts for row in payload["rows"]]
    return (
        sum(1 for row in rows if row["status"] == "ok"),
        sum(1 for row in rows if row["sentence"].startswith(MIGHT_NOT_BE_DONE)),
    )

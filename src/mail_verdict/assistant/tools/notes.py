"""
The person's notes: what the assistant keeps in mind about them, one page
per person that they read and edit themselves (`/api/assistant/notes`).
"Remember this" appends one line and can be taken back while that line is
still there.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import select

from mail_verdict.assistant.announce import announce_notes
from mail_verdict.assistant.tools.base import (
    Plan,
    PlannedChange,
    ReceiptDraft,
    ToolContext,
    ToolResult,
    ToolSpec,
)
from mail_verdict.assistant.tools.common import Guard, ToolRefusal, failure
from mail_verdict.database.models import AssistantNotes

MAX_NOTES = 20000  # the notes page's own limit (AssistantNotes in the API schemas)


def note_line(text: str) -> str:
    """One note as it sits in the page: a bullet on a single line."""
    one_line = " ".join(text.split())
    if not one_line:
        raise ToolRefusal("There is nothing to remember in that.")
    return f"- {one_line}"


def append_note(body: str, line: str) -> str:
    """The notes with this line added at the end."""
    return f"{body.rstrip()}\n{line}\n" if body.strip() else f"{line}\n"


def remove_note(body: str, line: str) -> str | None:
    """The notes without the last occurrence of this line, or None when the
    page no longer has it."""
    lines = body.split("\n")
    for index in range(len(lines) - 1, -1, -1):
        if lines[index] == line:
            del lines[index]
            return "\n".join(lines)
    return None


async def _read(ctx: ToolContext) -> str:
    async with ctx.db.session() as session:
        found = await session.scalar(
            select(AssistantNotes.body).where(AssistantNotes.user_id == ctx.scope.require_user())
        )
    return found or ""


async def _write(ctx: ToolContext, body: str) -> None:
    now = datetime.now(timezone.utc)
    user_id = ctx.scope.require_user()
    async with ctx.db.session() as session:
        row = await session.get(AssistantNotes, user_id)
        if row is None:
            session.add(AssistantNotes(user_id=user_id, body=body, updated_at=now))
        else:
            row.body = body
            row.updated_at = now
    await announce_notes(user_id, now)


class NoArgs(BaseModel):
    pass


async def _read_notes(ctx: ToolContext, args: NoArgs, guard: Guard) -> ToolResult:
    body = await _read(ctx)
    return ToolResult(content=body or "(the notes are empty)", sentence="Read your notes")


class RememberArgs(BaseModel):
    note: str = Field(
        min_length=1, max_length=500,
        description="One fact or preference as a short sentence addressed to the person, who "
        'reads and edits these notes: "You always bring dessert to book club", "Your Work '
        'calendar is read-only"',
    )


async def _plan_remember(ctx: ToolContext, args: RememberArgs) -> Plan:
    line = note_line(args.note)
    body = await _read(ctx)
    if line in body.split("\n"):
        raise ToolRefusal("That is already in the notes.")
    if len(append_note(body, line)) > MAX_NOTES:
        raise ToolRefusal("The notes are full; the person has to shorten them first.")
    return Plan(
        kind="notes.remember",
        changes=[PlannedChange(sentence=f"Remember: {line[2:]}")],
    )


async def _run_remember(ctx: ToolContext, args: RememberArgs, guard: Guard) -> ToolResult:
    try:
        line = note_line(args.note)
        body = await _read(ctx)
        if line in body.split("\n"):
            raise ToolRefusal("That is already in the notes.")
        grown = append_note(body, line)
        if len(grown) > MAX_NOTES:
            raise ToolRefusal("The notes are full; the person has to shorten them first.")
    except ToolRefusal as exc:
        return failure(str(exc))
    await _write(ctx, grown)
    return ToolResult(
        content="Remembered.",
        receipts=[ReceiptDraft(f"Remembered: {line[2:]}", "note", undo={"line": line})],
    )


async def _undo_remember(ctx: ToolContext, data: dict[str, Any]) -> bool:
    shorter = remove_note(await _read(ctx), data["line"])
    if shorter is None:
        return False
    await _write(ctx, shorter)
    return True


TOOLS: list[ToolSpec] = [
    ToolSpec(
        "read_notes", "What is kept in mind about the person.", NoArgs, _read_notes,
        starting=lambda a: "Reading your notes",
    ),
    ToolSpec(
        "remember",
        "Add a line to the person's notes so that later chats know it: a correction, a "
        "preference, a fact about their calendars or contacts. Only when they ask you to "
        "remember something or correct you. Write the line in the second person (\"You "
        "prefer short mails\"), never about \"the person\".",
        RememberArgs, _run_remember, plan=_plan_remember, undo=_undo_remember,
    ),
]

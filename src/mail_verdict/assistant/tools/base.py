"""
What a tool of the assistant is.

A tool is one thing the model may ask for. A reading tool has `run` only. A
changing tool also has `plan`, which says -- without changing anything --
what the call would do: the kind of change (assistant/policy.py), one row
per change in words, and the card to show if it has to wait. The loop
decides from the plan whether the call waits, shows the plan's rows as the
confirmation, and calls `run` only once it may. `run` returns what the
model is told and the receipt rows of what was actually done.

Every sentence a person reads about a call is written here, by the tool,
from its arguments and its result. The model's text never enters a plan or
a receipt.

Each module beside this one exports `TOOLS: list[ToolSpec]`; registry.py
collects them.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from mail_verdict.api.assistant_schemas import (
    Chip,
    FieldChange,
    ItemWarning,
    ReceiptIcon,
    ReceiptStatus,
)
from mail_verdict.assistant.policy import ActionKind

if TYPE_CHECKING:
    from mail_verdict.auth.scope import Scope
    from mail_verdict.database.connection import DatabaseConnection


class ToolRefused(Exception):
    """A call the tool will not make, raised from `plan` or `run`: the
    request itself is wrong (an unknown folder, a rule a person could not
    write by hand either), not the tool. Its text is what the model is
    told, so it must say what to change; no card is shown and nothing is
    done."""


@dataclass(frozen=True)
class ToolContext:
    """What a call runs with.

    Attributes:
        db: Database connection
        scope: The chat owner's scope, built for this call, admin dropped:
            every read and write a tool makes goes through it
        owner_is_admin: The owner's real role, for the one check that
            follows what the person could do by hand (which rule effects
            they may write)
        chat_id: The chat the call belongs to
        run_id: The run the call belongs to
        timezone: The device's IANA zone, if the client sent one
    """

    db: DatabaseConnection
    scope: Scope
    owner_is_admin: bool
    chat_id: uuid.UUID
    run_id: uuid.UUID
    timezone: str | None = None


@dataclass(frozen=True)
class PlannedChange:
    """One change a call would make: a confirmation row before, a receipt
    row after.

    Attributes:
        sentence: In the imperative, naming the account, calendar or
            address book where it matters ("Move 3 mails to Archive")
        chips: The things themselves, at most the first fifty
        total_count: How many things the change covers
        changes: For an edit, each field with its old and new value
    """

    sentence: str
    chips: list[Chip] = field(default_factory=list)
    total_count: int = 1
    changes: list[FieldChange] = field(default_factory=list)


@dataclass(frozen=True)
class Plan:
    """What a changing call would do, worked out without doing it.

    Attributes:
        kind: The kind of change, which decides whether it waits. A tool
            names the strictest kind that applies: changing an event that
            has guests is `event.scheduling`, not `event.update`
        changes: One per change
        warnings: What the person must not overlook
        card: For a kind shown as a send preview or a rule proposal, that
            item's own fields (api/assistant_schemas.py)
        guard: What `run` needs to tell whether a thing changed between
            the plan and the approval (a mail's folder, a rule revision);
            stored with the waiting item and handed back to `run`
    """

    kind: ActionKind
    changes: list[PlannedChange]
    warnings: list[ItemWarning] = field(default_factory=list)
    card: dict[str, Any] = field(default_factory=dict)
    guard: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ReceiptDraft:
    """One change as it turned out.

    Attributes:
        sentence: What happened ("Moved Invoice 4411 to Receipts"), or for
            `failed` what did not
        status: `ok` or `failed`
        error: Why it failed, in plain words
        undo: What `ToolSpec.undo` needs to take the change back, or None
            for a change that cannot be; never shown to anyone
        undo_until: When taking it back stops working, where that is known
    """

    sentence: str
    icon: ReceiptIcon = "other"
    chips: list[Chip] = field(default_factory=list)
    status: ReceiptStatus = "ok"
    error: str | None = None
    undo: dict[str, Any] | None = None
    undo_until: datetime | None = None


@dataclass(frozen=True)
class ToolResult:
    """What a call produced.

    Attributes:
        content: What the model is told, as text
        is_error: Whether the model is told the call failed
        error: For a reading call that failed, why, in plain words for the
            person; `content` is what the model is told
        sentence: For a reading call, the activity step in plain words
            ("Searched your mail for heater")
        chips: For a reading call, what was looked at
        external: The call sent something outside this server
        receipts: For a changing call, one per change made or failed
        stale: For a call that waited: what it was approved on changed
            meanwhile (a rule revision moved, a mail was filed elsewhere), so
            nothing was done; `content` tells the model what to do instead
        card: For a call that waited on a card, fields of that card to set
            from the result: a send's `outbox_id` and `undo_send_until`
    """

    content: str
    is_error: bool = False
    error: str | None = None
    sentence: str = ""
    chips: list[Chip] = field(default_factory=list)
    external: bool = False
    receipts: list[ReceiptDraft] = field(default_factory=list)
    stale: bool = False
    card: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ToolSpec:
    """One tool.

    Attributes:
        name: The name the model calls it by
        description: What the model is told it does
        input_model: Its arguments; the JSON Schema the model sees is this
            model's, and a call is validated against it before anything runs
        run: Carry the call out. For a changing tool, `guard` is the plan's
            guard when the call waited, else None
        plan: Set for a changing tool, None for a reading one
        undo: Take back one receipt of this tool, given its `undo` data;
            returns whether it did. None where nothing can be taken back
        starting: The activity line while a reading call runs ("Searching
            your mail for heater"), from its arguments
        own_data: A reading tool whose result holds only what the person or
            the app wrote (their folders, rules, notes, the names of their
            calendars). Every other reading call counts as reading someone
            else's words (policy.ASK_AFTER_OTHERS_WORDS)
    """

    name: str
    description: str
    input_model: type[BaseModel]
    run: Callable[[ToolContext, Any, dict[str, Any] | None], Awaitable[ToolResult]]
    plan: Callable[[ToolContext, Any], Awaitable[Plan]] | None = None
    undo: Callable[[ToolContext, dict[str, Any]], Awaitable[bool]] | None = None
    starting: Callable[[Any], str] | None = None
    own_data: bool = False

    @property
    def changes(self) -> bool:
        """Whether the tool changes anything."""
        return self.plan is not None

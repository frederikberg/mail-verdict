"""
What setup needs from the chat it works in.

Setup puts items of its own into a chat -- the connection test card, a
secret request -- and changes them later: the card when the test ends and
while the first sync counts folders, a secret request when the person saves
its value. Writing an item (its seq, the chat's version, the announcement)
and making the assistant carry on belong to the chat itself, so the chat
hands setup a ChatWriter once, at startup (`connect`), and setup calls
nothing else.
"""

from __future__ import annotations

import uuid
from typing import Any, Protocol


class ChatWriter(Protocol):
    """The chat side setup writes through."""

    async def add_item(
        self, chat_id: uuid.UUID, run_id: uuid.UUID | None, fields: dict[str, Any],
    ) -> uuid.UUID:
        """
        Append an item to a chat and announce it.

        Args:
            chat_id: The chat
            run_id: The run the item belongs to, None outside a run
            fields: The item's own fields as api/assistant_schemas.py names
                them for its kind, `kind` and `fallback_text` included; the
                chat adds id, chat_id, seq, version, run_id and the times

        Returns:
            The new item's id
        """
        ...

    async def update_item(
        self, chat_id: uuid.UUID, item_id: uuid.UUID, fields: dict[str, Any],
    ) -> None:
        """Replace the given fields of an item, give it the chat's next
        version and announce it."""
        ...

    async def carry_on(self, chat_id: uuid.UUID, note: str) -> None:
        """Let the assistant go on in a chat without the person writing:
        queue a run whose input is `note`, shown to the model and not as a
        message of the person's."""
        ...


_writer: ChatWriter | None = None


def connect(writer: ChatWriter) -> None:
    """Give setup the chat to write through. Called once at startup."""
    global _writer
    _writer = writer


def disconnect() -> None:
    """Forget the writer (tests)."""
    global _writer
    _writer = None


def writer() -> ChatWriter:
    """
    The connected writer.

    Raises:
        RuntimeError: Nothing was connected, which leaves setup unable to
            show anything in a chat
    """
    if _writer is None:
        raise RuntimeError("assistant setup has no ChatWriter: call assistant.setup.chat.connect")
    return _writer

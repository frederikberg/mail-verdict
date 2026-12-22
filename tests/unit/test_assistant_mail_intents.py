"""A chat opened from a mail with an intent: every intent a client may send
reaches the assistant as its own wish, never as the plain "ask" a missing
mapping falls back to."""

from __future__ import annotations

import uuid
from typing import get_args

import mail_verdict.database  # noqa: F401 -- the auth/database import cycle resolves from this side
from mail_verdict.api.assistant_schemas import ChatStarter, MailIntent
from mail_verdict.assistant.loop import starter_instruction


def _instruction(intent: str | None) -> str:
    starter = ChatStarter(kind="mail", intent=intent, message_id=uuid.uuid4())
    text = starter_instruction(starter.model_dump(mode="json"))
    assert text is not None
    return text.replace(str(starter.message_id), "<mail>")


def test_every_mail_intent_has_an_instruction_of_its_own() -> None:
    intents = get_args(MailIntent)
    assert "add_to_contacts" in intents
    instructions = {intent: _instruction(intent) for intent in intents}
    assert len(set(instructions.values())) == len(intents), instructions
    assert instructions["ask"] == _instruction(None)


def test_adding_to_contacts_names_the_sender_and_the_mail() -> None:
    text = _instruction("add_to_contacts")
    assert "[[mail:<mail>]]" in text
    assert "sender" in text and "contacts" in text

"""The assistant's wire shapes and confirm policy hold the properties clients
and the loop rely on."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

import pytest
from pydantic import BaseModel, SecretStr, TypeAdapter

from mail_verdict.api import assistant_schemas as schemas
from mail_verdict.api.events import SSE_EVENT_TYPES
from mail_verdict.assistant.policy import (
    ACTION_KINDS,
    CARD_KINDS,
    CONFIRM_POLICY,
    EXCLUSIVE_KINDS,
    must_confirm,
)

_NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
_BASE: dict[str, Any] = {
    "id": str(uuid.uuid4()), "chat_id": str(uuid.uuid4()), "seq": 1, "version": 1,
    "created_at": _NOW.isoformat(), "updated_at": _NOW.isoformat(), "fallback_text": "x",
}
_IDENTITY = {
    "identity_id": str(uuid.uuid4()), "account_id": str(uuid.uuid4()), "address": "a@example.com",
}
# The least a payload of each kind must carry beyond the base.
_MINIMAL: dict[str, dict[str, Any]] = {
    "user_message": {"text": "hi"},
    "assistant_text": {"text": "hi"},
    "activity": {"state": "running", "summary": "Reading"},
    "receipt": {"rows": []},
    "confirmation": {"state": "open", "title": "Move 3 mails", "rows": []},
    "send_preview": {
        "state": "open", "account_id": str(uuid.uuid4()), "from_identity": _IDENTITY, "to": [],
        "subject": "s", "body_text": "b",
    },
    "rule_proposal": {"state": "open", "title": "New rule", "rules": []},
    "secret_request": {
        "state": "open", "prompt": "p", "secret_name": "password", "field_label": "Password",
    },
    "connection_test": {"state": "running", "title": "Testing", "rows": []},
    "summary_divider": {"text": "t", "summary": "s"},
    "notice": {"text": "Stopped."},
}
_ITEM = TypeAdapter(schemas.ChatItem)


def test_the_minimal_payloads_cover_every_kind() -> None:
    assert set(_MINIMAL) == set(schemas.ITEM_KINDS)
    assert len(schemas.ITEM_KINDS) == len(set(schemas.ITEM_KINDS))


@pytest.mark.parametrize("kind", schemas.ITEM_KINDS)
def test_an_item_of_each_kind_is_read_by_its_kind_and_carries_a_fallback(kind: str) -> None:
    item = _ITEM.validate_python({**_BASE, "kind": kind, **_MINIMAL[kind]})
    assert item.kind == kind
    assert item.fallback_text == "x"
    assert _ITEM.dump_python(item, mode="json")["kind"] == kind


def test_an_item_without_fallback_text_is_refused() -> None:
    payload = {**_BASE, "kind": "notice", "text": "x"}
    del payload["fallback_text"]
    with pytest.raises(ValueError, match="fallback_text"):
        _ITEM.validate_python(payload)


def test_every_assistant_event_has_a_declared_payload() -> None:
    assistant_events = {name for name in SSE_EVENT_TYPES if name.startswith("assistant.")}
    assert set(schemas.EVENT_PAYLOADS) == assistant_events


def _secret_fields(model: type[BaseModel]) -> set[str]:
    return {
        name for name, field in model.model_fields.items() if field.annotation is SecretStr
    }


def test_only_the_secret_request_models_have_a_field_for_a_secret_value() -> None:
    carrying = {
        name for name, value in vars(schemas).items()
        if isinstance(value, type) and issubclass(value, BaseModel) and _secret_fields(value)
    }
    assert carrying == {"SecretInput", "SecretSetRequest", "AssistantKeyUpdate"}
    assert "value" not in schemas.ChatSecret.model_fields


def test_a_secret_value_does_not_survive_serialising_its_request_model() -> None:
    request = schemas.SecretSetRequest(name="password", value=SecretStr("correct horse"))
    assert "correct horse" not in request.model_dump_json()
    assert "correct horse" not in repr(request)


def test_every_action_kind_has_a_policy() -> None:
    assert set(CONFIRM_POLICY) == set(ACTION_KINDS)
    assert set(CARD_KINDS) <= set(ACTION_KINDS)


def test_a_kind_with_a_card_of_its_own_always_waits() -> None:
    assert {CONFIRM_POLICY[kind] for kind in EXCLUSIVE_KINDS} == {"always"}


@pytest.mark.parametrize(
    ("kind", "switch", "count", "expected"),
    [
        ("mail.send", False, 1, True),
        ("event.delete", False, 1, True),
        ("mail.move", False, 1, False),
        ("mail.move", True, 1, True),
        ("mail.move", False, 21, True),
        ("mail.move", False, 20, False),
        ("account.create", True, 1, False),
    ],
)
def test_what_waits_for_a_yes(kind: Any, switch: bool, count: int, expected: bool) -> None:
    waits = must_confirm(
        kind, ask_before_changes=switch, target_count=count, bulk_threshold=20,
        read_others_words=False,
    )
    assert waits is expected


def test_what_counts_as_reading_someone_elses_words_since_the_persons_message() -> None:
    from mail_verdict.assistant.loop import read_others_words, sent_line
    from mail_verdict.assistant.model import APP_NOTE_PREFIX
    from mail_verdict.assistant.tools.registry import all_tools

    tools = all_tools()

    def person(text: str) -> dict[str, Any]:
        return {"role": "user", "content": [
            {"type": "text", "text": f"{sent_line('Europe/Berlin', _NOW)}\n{text}"},
        ]}

    def app_note() -> dict[str, Any]:
        return {"role": "user", "content": [{"type": "text", "text": f"{APP_NOTE_PREFIX} x"}]}

    def calls(*blocks: tuple[str, str]) -> dict[str, Any]:
        return {"role": "assistant", "content": [
            {"type": kind, "id": name, "name": name, "input": {}} for kind, name in blocks
        ]}

    def read(*messages: dict[str, Any], compacted: bool = False) -> bool:
        return read_others_words(list(messages), tools, compacted=compacted)

    assert not read(person("Remember I drink tea"))
    assert not read(person("hi"), calls(("tool_use", "list_folders"), ("tool_use", "move_mail")))
    assert read(person("hi"), calls(("tool_use", "read_mail")))
    assert read(person("hi"), calls(("server_tool_use", "web_search")))
    assert read(person("hi"), calls(("tool_use", "a_tool_added_later")))
    # An app's note is no new start; the person's next message is.
    assert read(person("hi"), calls(("tool_use", "get_event")), app_note())
    assert not read(calls(("tool_use", "read_mail")), person("Remember I drink tea"))
    # A summary of earlier epochs counts until the person writes again.
    assert read(app_note(), compacted=True)
    assert not read(app_note(), person("hi"), compacted=True)


def test_a_note_waits_after_someone_elses_words_with_the_switch_off() -> None:
    assert must_confirm(
        "notes.remember", ask_before_changes=False, target_count=1, bulk_threshold=20,
        read_others_words=True,
    )


def test_the_bulk_rule_can_be_switched_off() -> None:
    assert not must_confirm(
        "mail.move", ask_before_changes=False, target_count=500, bulk_threshold=0,
        read_others_words=False,
    )


def test_a_rule_proposal_carries_its_warnings_as_fields() -> None:
    item = _ITEM.validate_python({
        **_BASE, "kind": "rule_proposal", **_MINIMAL["rule_proposal"],
        "warnings": [{
            "code": "permanent_delete", "level": "danger", "stage_id": "r1",
            "text": "Deletes matching mail permanently.",
        }],
    })
    assert item.warnings[0].level == "danger"
    assert item.warnings[0].stage_id == "r1"


def test_a_pasted_secret_loses_the_line_break_and_spaces_at_its_ends() -> None:
    from pydantic import ValidationError

    from mail_verdict.api.assistant_schemas import SecretInput, SecretSetRequest

    assert SecretSetRequest(name="password", value=" pa ss\n").value.get_secret_value() == "pa ss"
    assert SecretInput(name="password", value="\tpass ").value.get_secret_value() == "pass"
    with pytest.raises(ValidationError):
        SecretSetRequest(name="password", value=" \n ")

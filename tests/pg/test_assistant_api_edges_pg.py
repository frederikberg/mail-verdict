"""
The assistant's routes at their edges, against a real database: the technical
details of every kind of item, a chat opened from a glaciered mail, and what
an attachment upload needs and is bounded by.

Built on the loop test's harness (scripted model, test tools, runner).
"""

from __future__ import annotations

import uuid

import pytest

from mail_verdict.assistant.model import fake_text, fake_tool_calls
from tests.pg.test_assistant_loop_pg import Harness, _call, harness  # noqa: F401


async def _details(harness: Harness, chat_id: uuid.UUID, item_id: str) -> dict[str, object]:  # noqa: F811
    async with harness.client() as client:
        response = await client.get(f"/assistant/chats/{chat_id}/items/{item_id}/details")
    assert response.status_code == 200, response.text
    body: dict[str, object] = response.json()
    return body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "card_kind"),
    [
        ("event.delete", "confirmation"),
        ("mail.send", "send_preview"),
        ("rules.change", "rule_proposal"),
    ],
)
async def test_the_details_of_a_card_that_waits_for_a_yes_are_readable(
    harness: Harness, kind: str, card_kind: str,  # noqa: F811
) -> None:
    harness.model.script += [_call(kind=kind), fake_text("Done.")]
    chat_id = await harness.chat()
    await harness.say(chat_id)
    await harness.runner.drain()
    card = (await harness.items(chat_id, card_kind))[0]

    details = await _details(harness, chat_id, card["id"])

    assert details["item_id"] == card["id"]
    assert details["calls"] == []


@pytest.mark.asyncio
async def test_the_details_of_an_activity_line_list_its_calls(
    harness: Harness,  # noqa: F811
) -> None:
    harness.model.script += [
        fake_tool_calls(("look-1", "look", {"query": "heater"})), fake_text("Nothing."),
    ]
    chat_id = await harness.chat()
    await harness.say(chat_id)
    await harness.runner.drain()
    activity = (await harness.items(chat_id, "activity"))[0]

    details = await _details(harness, chat_id, activity["id"])

    calls = details["calls"]
    assert isinstance(calls, list) and [c["tool"] for c in calls] == ["look"]

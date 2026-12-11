"""
The assistant's model adapter against a stand-in for the Anthropic client:
what goes into a request, what comes back for the next one, and how a
failed call is reported. No provider is called.

The response below is built from the SDK's own types in the shape the
Messages API documents (a thinking block, text, a tool call); it is not a
captured response.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import anthropic
import httpx
import pytest
from anthropic.types.beta import BetaMessage

from mail_verdict.assistant.chips import hide_markers
from mail_verdict.assistant.model import (
    AnthropicChatModel,
    ModelUnavailable,
    placed,
    replayable,
)
from mail_verdict.usage.allowance import month_bounds

_MESSAGE = {
    "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
    "content": [
        {"type": "thinking", "thinking": "", "signature": "c2lnbmF0dXJl"},
        {"type": "text", "text": "Let me look."},
        {"type": "tool_use", "id": "toolu_1", "name": "look", "input": {"query": "heater"}},
    ],
    "stop_reason": "tool_use", "stop_sequence": None,
    "usage": {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 100,
              "cache_creation_input_tokens": 20},
}


class _Event:
    def __init__(self, snapshot: str) -> None:
        self.type = "text"
        self.snapshot = snapshot


class _Stream:
    def __init__(self, message: BetaMessage) -> None:
        self._message = message

    def __aiter__(self) -> AsyncIterator[_Event]:
        async def events() -> AsyncIterator[_Event]:
            yield _Event("Let me")
            yield _Event("Let me look.")

        return events()

    async def get_final_message(self) -> BetaMessage:
        return self._message


class _Client:
    """Records requests; answers with `_MESSAGE` or raises `error`."""

    api_key = "sk-ant-api03-configured-key"

    def __init__(self, error: Exception | None = None) -> None:
        self.requests: list[dict[str, Any]] = []
        self.error = error
        self.beta = self
        self.messages = self

    def with_options(self, **_: Any) -> _Client:
        return self

    @asynccontextmanager
    async def stream(self, **request: Any) -> AsyncIterator[_Stream]:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        yield _Stream(BetaMessage.model_validate(_MESSAGE))


def _model(client: _Client, *, web_lookup: bool = False) -> AnthropicChatModel:
    return AnthropicChatModel(
        client,  # type: ignore[arg-type]
        model="claude-opus-5-5", effort="medium", max_tokens=16000, timeout_seconds=60,
        web_lookup=web_lookup,
    )


@pytest.mark.asyncio
async def test_a_turn_comes_back_ready_to_be_sent_again() -> None:
    client = _Client()
    seen: list[str] = []

    async def on_text(text: str) -> None:
        seen.append(text)

    reply = await _model(client).reply(
        system="S", tools=[{"name": "look", "description": "d", "input_schema": {}}],
        messages=[{"role": "user", "content": "hi"}], on_text=on_text,
    )

    assert reply.stop_reason == "tool_use"
    assert reply.content[0] == {"type": "thinking", "thinking": "", "signature": "c2lnbmF0dXJl"}
    assert reply.content[2]["input"] == {"query": "heater"}
    assert reply.tokens.input == 130 and reply.tokens.cache_read == 100
    assert seen[-1] == "Let me look."


@pytest.mark.asyncio
async def test_the_request_keeps_old_thinking_usable_and_caches_the_prefix() -> None:
    client = _Client()

    await _model(client, web_lookup=True).reply(
        system="S", tools=[{"name": "look", "description": "d", "input_schema": {}}],
        messages=[], allow_tools=False,
    )

    request = client.requests[0]
    assert request["thinking"]["block_binding"] == {"prefix_mismatch_behavior": "drop_block"}
    assert "thinking-binding-controls-2026-08-01" in request["betas"]
    assert request["output_config"] == {"effort": "medium"}
    assert request["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert request["tools"][-1]["type"].startswith("web_search")
    assert request["tools"][-1]["max_uses"] > 0
    assert request["tool_choice"] == {"type": "none"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "reason"), [(429, "rate_limited"), (401, "auth"),
                                                (529, "overloaded"), (400, "rejected")])
async def test_a_failed_call_is_reported_by_its_kind(status: int, reason: str) -> None:
    request = httpx.Request("POST", "https://api.example/v1/messages")
    response = httpx.Response(status, request=request, json={"error": {"message": "no"}})
    error_class = {429: anthropic.RateLimitError, 401: anthropic.AuthenticationError}.get(
        status, anthropic.InternalServerError if status >= 500 else anthropic.BadRequestError,
    )
    client = _Client(error_class("no", response=response, body=None))

    with pytest.raises(ModelUnavailable) as raised:
        await _model(client).reply(system="S", tools=[], messages=[])

    assert raised.value.reason == reason


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "error_class"), [
    (401, anthropic.AuthenticationError), (404, anthropic.NotFoundError),
])
async def test_a_refusal_carries_the_providers_words_without_key_material(
    status: int, error_class: type[anthropic.APIStatusError],
) -> None:
    said = (
        f"invalid key {_Client.api_key}, hint sk-ant-****wxyz; "
        "model: claude-not-a-model"
    )
    request = httpx.Request("POST", "https://api.example/v1/messages")
    body = {"type": "error", "error": {"type": "x", "message": said}}
    response = httpx.Response(status, request=request, json=body)
    client = _Client(error_class("refused", response=response, body=body))

    with pytest.raises(ModelUnavailable) as raised:
        await _model(client).reply(system="S", tools=[], messages=[])

    shown = raised.value.provider_said
    assert shown is not None and "claude-not-a-model" in shown
    assert _Client.api_key not in shown and "wxyz" not in shown


def test_after_a_fallback_only_text_and_paired_server_calls_of_the_declined_part_remain() -> None:
    content = [
        {"type": "thinking", "thinking": "", "signature": "a"},
        {"type": "text", "text": "partial"},
        {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {}},
        {"type": "web_search_tool_result", "tool_use_id": "s1", "content": []},
        {"type": "server_tool_use", "id": "s2", "name": "web_search", "input": {}},
        {"type": "tool_use", "id": "t1", "name": "look", "input": {}},
        {"type": "fallback", "from": {"model": "a"}, "to": {"model": "b"}},
        {"type": "thinking", "thinking": "", "signature": "b"},
        {"type": "text", "text": "rest"},
    ]

    kept = replayable(content)

    assert [b["type"] for b in kept] == [
        "text", "server_tool_use", "web_search_tool_result", "fallback", "thinking", "text",
    ]
    assert replayable(content[:2]) == content[:2]


def test_markers_never_show_while_the_text_grows() -> None:
    growing = "See [[mail:0f4c1b2e-1111-4222-8333-444455556666]] and [[mail:0f4c"

    assert hide_markers(growing) == "See  and "
    assert hide_markers("forged [[chip:0]]") == "forged "
    assert hide_markers("Done.\n\n[[title:Bike serv") == "Done."
    assert hide_markers("Done. [[title:Bike service]]") == "Done."


def test_the_month_turns_over_at_new_year() -> None:
    start, end = month_bounds(datetime(2026, 12, 31, 23, 0, tzinfo=UTC))

    assert (start, end) == (datetime(2026, 12, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC))


def test_a_system_message_never_stands_before_a_user_message() -> None:
    note = {"role": "system", "content": "Notes changed."}
    answered = [{"role": "user", "content": "a"}, note, {"role": "assistant", "content": "b"}]
    unanswered = [
        {"role": "user", "content": [{"type": "text", "text": "a"}]}, note,
        {"role": "user", "content": "c"},
    ]

    assert placed(answered) == answered
    assert placed([*answered[:2]]) == answered[:2]
    folded = placed(unanswered)
    assert [m["role"] for m in folded] == ["user", "user"]
    assert "Notes changed." in folded[0]["content"][-1]["text"]

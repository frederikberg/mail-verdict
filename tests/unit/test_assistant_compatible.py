"""
The assistant on OpenAI's APIs against stand-ins for the client: what a
stored conversation becomes in each API, and what an answer becomes for
the next call. No provider is called.

The streamed chunks and events are built from the SDK's own types in the
shapes the two APIs document (a call's arguments arriving in pieces, two
calls in one answer, token counts in a last chunk without choices); they
are not captured responses.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx
import openai
import pytest
from openai.types.chat import ChatCompletionChunk
from openai.types.responses import Response, ResponseCompletedEvent, ResponseTextDeltaEvent

from mail_verdict.assistant.compatible import (
    ChatCompletionsModel,
    ResponsesModel,
    chat_messages,
    response_input,
)
from mail_verdict.assistant.model import INVALID_ARGUMENTS, ModelUnavailable

_IMAGE = {"type": "base64", "media_type": "image/png", "data": "aW1n"}
_PDF = {"type": "base64", "media_type": "application/pdf", "data": "cGRm"}

# A chat Anthropic answered first: thinking, a web search, two calls whose
# results arrive with an app note stored between call and results.
_CONVERSATION: list[dict[str, Any]] = [
    {"role": "user", "content": [
        {"type": "text", "text": "[Sent Monday] What is in these?"},
        {"type": "image", "source": _IMAGE}, {"type": "document", "source": _PDF},
    ]},
    {"role": "assistant", "content": [
        {"type": "thinking", "thinking": "", "signature": "c2ln"},
        {"type": "server_tool_use", "id": "srv_1", "name": "web_search", "input": {"query": "q"}},
        {"type": "web_search_tool_result", "tool_use_id": "srv_1", "content": []},
        {"type": "text", "text": "Let me look."},
        {"type": "tool_use", "id": "toolu_1", "name": "look", "input": {"query": "heater"}},
        {"type": "tool_use", "id": "toolu_2", "name": "look", "input": {INVALID_ARGUMENTS: "{bad"}},
    ]},
    {"role": "system", "content": "The notes changed."},
    {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": "Two mails."},
        {"type": "tool_result", "tool_use_id": "toolu_2", "content": "Not valid.",
         "is_error": True},
    ]},
    {"role": "assistant", "content": [{"type": "thinking", "thinking": "", "signature": "x"}]},
    {"role": "user", "content": "Thanks"},
]


def test_chat_completions_get_every_call_answered_before_anything_else() -> None:
    messages = chat_messages("S", _CONVERSATION)

    assert messages[0] == {"role": "system", "content": "S"}
    calling = next(i for i, m in enumerate(messages) if m.get("tool_calls"))
    ids = [c["id"] for c in messages[calling]["tool_calls"]]
    following = messages[calling + 1:calling + 1 + len(ids)]
    assert [(m["role"], m["tool_call_id"]) for m in following] == [("tool", i) for i in ids]
    assert following[1]["content"].startswith("Error")
    assert messages[calling]["tool_calls"][1]["function"]["arguments"] == "{bad"
    note = messages[calling + 1 + len(ids)]
    assert note["role"] == "user" and "The notes changed." in note["content"]
    assert [m["role"] for m in messages].count("system") == 1
    parts = messages[1]["content"]
    assert {p["type"] for p in parts} == {"text", "image_url", "file"}
    assert "c2ln" not in str(messages) and "srv_1" not in str(messages)
    assert messages[-1]["role"] == "user" and "Thanks" in str(messages[-1]["content"])


def test_responses_get_every_call_answered_before_anything_else() -> None:
    items = response_input(_CONVERSATION)

    calls = [i for i, item in enumerate(items) if item.get("type") == "function_call"]
    outputs = [items[i + len(calls)] for i in calls]
    assert [o["type"] for o in outputs] == ["function_call_output"] * 2
    assert [o["call_id"] for o in outputs] == [items[i]["call_id"] for i in calls]
    note = items[calls[-1] + len(calls) + 1]
    assert note["role"] == "user" and "The notes changed." in note["content"]
    assert {p["type"] for p in items[0]["content"]} == {"input_text", "input_image", "input_file"}
    assert "c2ln" not in str(items) and "srv_1" not in str(items)


class _Stream:
    def __init__(self, events: list[Any]) -> None:
        self._events = events

    def __aiter__(self) -> AsyncIterator[Any]:
        async def events() -> AsyncIterator[Any]:
            for event in self._events:
                if isinstance(event, Exception):
                    raise event
                yield event

        return events()


class _Client:
    """Records requests; streams `events`."""

    api_key = "sk-proj-configured-key"

    def __init__(self, events: list[Any]) -> None:
        self.events = events
        self.requests: list[dict[str, Any]] = []
        self.chat = self
        self.completions = self
        self.responses = self

    def with_options(self, **_: Any) -> _Client:
        return self

    async def create(self, **request: Any) -> _Stream:
        self.requests.append(request)
        return _Stream(self.events)


def _chunk(delta: dict[str, Any], finish: str | None = None,
           usage: dict[str, Any] | None = None) -> ChatCompletionChunk:
    return ChatCompletionChunk.model_validate({
        "id": "c", "object": "chat.completion.chunk", "created": 0, "model": "Kimi-K2.6",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}] if delta or finish
        else [],
        "usage": usage,
    })


def _call_piece(index: int, call_id: str | None, name: str | None, args: str) -> dict[str, Any]:
    function: dict[str, Any] = {"arguments": args}
    if name:
        function["name"] = name
    return {"tool_calls": [{"index": index, "id": call_id, "type": "function",
                            "function": function}]}


def _chat_model(client: _Client) -> ChatCompletionsModel:
    return ChatCompletionsModel(
        client,  # type: ignore[arg-type]
        provider="custom", base_url="https://ai.example/v1", model="Kimi-K2.6", effort="low",
        max_tokens=16000, timeout_seconds=60,
    )


@pytest.mark.asyncio
async def test_a_streamed_answer_with_calls_in_pieces_comes_back_as_blocks() -> None:
    client = _Client([
        _chunk({"role": "assistant", "content": "Let"}),
        _chunk({"content": " me look."}),
        _chunk(_call_piece(0, "functions.look:0", "look", '{"que')),
        _chunk(_call_piece(1, "functions.look:1", "look", '{"query": "bill"}')),
        _chunk(_call_piece(0, None, None, 'ry": "heater"}')),
        _chunk({}, finish="tool_calls"),
        _chunk({}, usage={"prompt_tokens": 90, "completion_tokens": 12,
                          "total_tokens": 102, "prompt_tokens_details": {"cached_tokens": 32}}),
    ])
    seen: list[str] = []

    async def on_text(text: str) -> None:
        seen.append(text)

    reply = await _chat_model(client).reply(
        system="S", tools=[{"name": "look", "description": "d", "input_schema": {}}],
        messages=[{"role": "user", "content": "hi"}], on_text=on_text,
    )

    assert reply.stop_reason == "tool_use"
    assert reply.content[0] == {"type": "text", "text": "Let me look."}
    assert [(b["id"], b["input"]) for b in reply.content[1:]] == [
        ("functions.look:0", {"query": "heater"}), ("functions.look:1", {"query": "bill"}),
    ]
    assert reply.tokens.input == 90 and reply.tokens.cache_read == 32
    assert seen[-1] == "Let me look."
    request = client.requests[0]
    assert request["stream_options"] == {"include_usage": True}
    assert request["tools"][0]["function"]["name"] == "look"


@pytest.mark.asyncio
@pytest.mark.parametrize(("finish", "arguments", "stop", "parsed"), [
    ("stop", '{"query": "x"}', "tool_use", {"query": "x"}),
    ("length", '{"query": "x"}', "max_tokens", {"query": "x"}),
    ("tool_calls", "{bad", "tool_use", {INVALID_ARGUMENTS: "{bad"}),
])
async def test_a_call_counts_as_one_unless_cut_off_and_bad_arguments_are_kept_aside(
    finish: str, arguments: str, stop: str, parsed: dict[str, Any],
) -> None:
    client = _Client([_chunk(_call_piece(0, None, "look", arguments)), _chunk({}, finish=finish)])

    reply = await _chat_model(client).reply(system="S", tools=[], messages=[])

    assert reply.stop_reason == stop
    assert reply.content[0]["input"] == parsed
    assert reply.content[0]["id"]


@pytest.mark.asyncio
async def test_no_tools_allowed_means_none_may_be_called() -> None:
    client = _Client([_chunk({"content": "Summary."}, finish="stop")])

    await _chat_model(client).reply(
        system="S", tools=[{"name": "look", "description": "d", "input_schema": {}}],
        messages=[], allow_tools=False,
    )

    assert client.requests[0]["tool_choice"] == "none"


def _response(output: list[dict[str, Any]], **extra: Any) -> Response:
    return Response.model_validate({
        "id": "resp_1", "object": "response", "created_at": 0, "model": "gpt-6.2-sol",
        "status": "completed", "output": output, "parallel_tool_calls": True,
        "tool_choice": "auto", "tools": [],
        "usage": {"input_tokens": 77, "output_tokens": 20, "total_tokens": 97,
                  "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                  "output_tokens_details": {"reasoning_tokens": 8}},
        **extra,
    })


def _responses_model(client: _Client) -> ResponsesModel:
    return ResponsesModel(
        client,  # type: ignore[arg-type]
        provider="openai", base_url=None, model="gpt-6.2-sol", effort="medium",
        max_tokens=16000, timeout_seconds=60,
    )


@pytest.mark.asyncio
async def test_a_responses_answer_with_a_call_comes_back_as_blocks() -> None:
    final = _response([
        {"type": "reasoning", "id": "rs_1", "summary": []},
        {"type": "message", "id": "m1", "role": "assistant", "status": "completed",
         "content": [{"type": "output_text", "text": "Let me look.", "annotations": []}]},
        {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "look",
         "arguments": '{"query": "heater"}', "status": "completed"},
    ])
    client = _Client([
        ResponseTextDeltaEvent(type="response.output_text.delta", delta="Let me look.",
                               item_id="m1", output_index=1, content_index=0,
                               sequence_number=1, logprobs=[]),
        ResponseCompletedEvent(type="response.completed", response=final, sequence_number=2),
    ])

    reply = await _responses_model(client).reply(
        system="S", tools=[{"name": "look", "description": "d", "input_schema": {}}],
        messages=[{"role": "user", "content": "hi"}],
    )

    assert reply.stop_reason == "tool_use"
    assert reply.content == [
        {"type": "text", "text": "Let me look."},
        {"type": "tool_use", "id": "call_1", "name": "look", "input": {"query": "heater"}},
    ]
    assert reply.tokens.input == 77 and reply.tokens.output == 20
    request = client.requests[0]
    assert request["store"] is False and request["instructions"] == "S"
    assert request["reasoning"] == {"effort": "medium"}


@pytest.mark.asyncio
async def test_a_responses_answer_cut_off_says_so() -> None:
    final = _response(
        [{"type": "message", "id": "m1", "role": "assistant", "status": "incomplete",
          "content": [{"type": "output_text", "text": "Part", "annotations": []}]}],
        status="incomplete", incomplete_details={"reason": "max_output_tokens"},
    )
    client = _Client([
        ResponseCompletedEvent(type="response.completed", response=final, sequence_number=1),
    ])

    reply = await _responses_model(client).reply(system="S", tools=[], messages=[])

    assert reply.stop_reason == "max_tokens"


@pytest.mark.asyncio
@pytest.mark.parametrize(("error", "reason"), [
    (openai.APIError("No tool output found for call_1.", httpx.Request("POST", "https://x"),
                     body=None), "rejected"),
    (openai.APIConnectionError(request=httpx.Request("POST", "https://x")), "connection"),
])
async def test_an_error_inside_the_stream_is_a_refusal_and_a_lost_line_is_not(
    error: Exception, reason: str,
) -> None:
    client = _Client([error])

    with pytest.raises(ModelUnavailable) as raised:
        await _responses_model(client).reply(system="S", tools=[], messages=[])

    assert raised.value.reason == reason


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "error_class", "reason"), [
    (401, openai.AuthenticationError, "auth"), (404, openai.NotFoundError, "rejected"),
])
async def test_a_refused_call_carries_the_servers_words_without_key_material(
    status: int, error_class: type[openai.APIStatusError], reason: str,
) -> None:
    said = f"Incorrect API key provided: {_Client.api_key}; model gpt-not-a-model"
    response = httpx.Response(status, request=httpx.Request("POST", "https://x"))
    client = _Client([error_class("refused", response=response, body={"message": said})])

    with pytest.raises(ModelUnavailable) as raised:
        await _chat_model(client).reply(system="S", tools=[], messages=[])

    shown = raised.value.provider_said
    assert raised.value.reason == reason
    assert shown is not None and "gpt-not-a-model" in shown and _Client.api_key not in shown

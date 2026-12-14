"""
The assistant on OpenAI's APIs: OpenAI itself (`openai`) through the
Responses API, and any server speaking Chat Completions at
`assistant.base_url` (`custom`: Infomaniak, a self-hosted model) through
that. OpenAI takes function tools together with reasoning only on the
Responses API; compatible servers mostly serve Chat Completions alone.

The conversation is stored in the Messages API's block shape
(assistant_model_messages), which the rest of the assistant reads. Each
model here translates it for every request, and the answer back into
blocks, so nothing else knows which provider answered and a chat carries on
when the provider changes:

- text stays text; an image and a PDF go as data URLs (a server that takes
  no files refuses the request)
- a `tool_use` block becomes a function call and its `tool_result` the
  call's output; results come before the rest of the user message they
  were part of, since they must follow their call, and an app note
  standing between a call and its results moves after them
- a `system` message after the start becomes a user message marked as the
  app's (APP_NOTE_PREFIX): many compatible servers take a system message
  only first
- thinking, web search and fallback blocks of a turn Anthropic answered are
  left out

The provider's web search is not offered. Reasoning, where a model does
any, is not carried from one call to the next: neither API returns it in a
form this conversation keeps.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any

import openai

from mail_verdict.assistant.model import (
    APP_NOTE_PREFIX,
    INVALID_ARGUMENTS,
    ModelReply,
    ModelUnavailable,
    TextSink,
    scrubbed,
)
from mail_verdict.usage.tokens import TokenUsage, from_chat_completions, from_responses

logger = logging.getLogger(__name__)


# --- the stored conversation, read once for both APIs -------------------------

@dataclass
class _Turn:
    """One step of the conversation as both APIs see it.

    Attributes:
        kind: `note` (the app's words), `assistant`, `results` (outputs of
            the calls before), `user`
        text: The words of a note, a user turn or an assistant turn
        calls: An assistant turn's calls as (id, name, arguments text)
        results: (call id, output text) of a `results` turn
        files: A user turn's attachments as (media type, data URL)
    """

    kind: str
    text: str = ""
    calls: list[tuple[str, str, str]] = field(default_factory=list)
    results: list[tuple[str, str]] = field(default_factory=list)
    files: list[tuple[str, str]] = field(default_factory=list)


def _text_of(content: str | list[dict[str, Any]]) -> str:
    """The text of a message's content, blocks joined."""
    if isinstance(content, str):
        return content
    return "\n\n".join(str(b.get("text", "")) for b in content if b.get("type") == "text")


def _arguments(arguments: dict[str, Any]) -> str:
    """A tool call's input as the arguments text the model wrote."""
    if set(arguments) == {INVALID_ARGUMENTS}:
        return str(arguments[INVALID_ARGUMENTS])
    return json.dumps(arguments, ensure_ascii=False)


def _user_turns(content: str | list[dict[str, Any]]) -> list[_Turn]:
    """A user message: the results of the previous turn's calls first, then
    what else it says."""
    if isinstance(content, str):
        return [_Turn("user", text=content)]
    results: list[tuple[str, str]] = []
    texts: list[str] = []
    files: list[tuple[str, str]] = []
    for block in content:
        kind = block.get("type")
        source = block.get("source") or {}
        if kind == "tool_result":
            text = _text_of(block.get("content") or "")
            results.append((
                str(block["tool_use_id"]), f"Error: {text}" if block.get("is_error") else text,
            ))
        elif kind == "text":
            texts.append(str(block["text"]))
        elif kind in ("image", "document") and source.get("type") == "base64":
            media = str(source["media_type"])
            files.append((media, f"data:{media};base64,{source['data']}"))
    turns = [_Turn("results", results=results)] if results else []
    if texts or files:
        turns.append(_Turn("user", text="\n\n".join(texts), files=files))
    return turns


def _turns(messages: list[dict[str, Any]]) -> list[_Turn]:
    """The stored conversation as turns (see the module docstring)."""
    turns: list[_Turn] = []
    held: list[_Turn] = []
    for message in messages:
        role, content = message["role"], message["content"]
        if role == "system":
            note = _Turn("note", text=f"{APP_NOTE_PREFIX} {_text_of(content)}")
            awaiting = bool(turns) and turns[-1].kind == "assistant" and bool(turns[-1].calls)
            (held if awaiting or held else turns).append(note)
            continue
        if role == "assistant":
            text = _text_of(content).strip()
            calls = [] if isinstance(content, str) else [
                (str(b["id"]), str(b["name"]), _arguments(b.get("input") or {}))
                for b in content if b.get("type") == "tool_use"
            ]
            if text or calls:
                turns += held
                held = []
                turns.append(_Turn("assistant", text=text, calls=calls))
            continue
        for turn in _user_turns(content):
            turns.append(turn)
            if turn.kind == "results":
                turns += held
                held = []
    return turns + held


def _input(arguments: str) -> dict[str, Any]:
    """A call's arguments text as a tool input; text that is not a JSON
    object is kept under INVALID_ARGUMENTS."""
    try:
        parsed = json.loads(arguments) if arguments.strip() else {}
    except ValueError:
        parsed = None
    return parsed if isinstance(parsed, dict) else {INVALID_ARGUMENTS: arguments}


def _blocks(text: str, calls: list[tuple[str, str, str]]) -> list[dict[str, Any]]:
    """An answer as the Messages API's blocks; a call without an id gets one."""
    content: list[dict[str, Any]] = [{"type": "text", "text": text}] if text.strip() else []
    content += [
        {"type": "tool_use", "id": call_id or f"call_{uuid.uuid4().hex}", "name": name,
         "input": _input(arguments)}
        for call_id, name, arguments in calls
    ]
    return content


def _stop_reason(*, cut_off: bool, refused: bool, calls: bool) -> str:
    """The Messages API's stop reason of an answer. One with calls counts as
    calling tools whatever the server reported (some report `stop`), unless
    it was cut off or refused."""
    if cut_off:
        return "max_tokens"
    if refused:
        return "refusal"
    return "tool_use" if calls else "end_turn"


# --- Chat Completions ---------------------------------------------------------

def chat_messages(system: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The system prompt and a stored conversation as Chat Completions
    messages."""
    out: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for turn in _turns(messages):
        if turn.kind == "note":
            out.append({"role": "user", "content": turn.text})
        elif turn.kind == "assistant":
            message: dict[str, Any] = {"role": "assistant", "content": turn.text or None}
            if turn.calls:
                message["tool_calls"] = [
                    {"id": i, "type": "function", "function": {"name": n, "arguments": a}}
                    for i, n, a in turn.calls
                ]
            out.append(message)
        elif turn.kind == "results":
            out += [{"role": "tool", "tool_call_id": i, "content": t} for i, t in turn.results]
        else:
            parts: list[dict[str, Any]] = [{"type": "text", "text": turn.text}] if turn.text else []
            for media, url in turn.files:
                parts.append(
                    {"type": "file", "file": {"filename": "attachment.pdf", "file_data": url}}
                    if media == "application/pdf" else
                    {"type": "image_url", "image_url": {"url": url}}
                )
            out.append({"role": "user", "content": parts})
    return out


def chat_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Tool definitions of the Messages API's shape as Chat Completions
    functions."""
    return [
        {"type": "function", "function": {
            "name": t["name"], "description": t.get("description", ""),
            "parameters": t.get("input_schema") or {"type": "object", "properties": {}},
        }}
        for t in tools
    ]


# --- Responses ----------------------------------------------------------------

def response_input(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A stored conversation as Responses API input items."""
    items: list[dict[str, Any]] = []
    for turn in _turns(messages):
        if turn.kind == "note":
            items.append({"role": "user", "content": turn.text})
        elif turn.kind == "assistant":
            if turn.text:
                items.append({"role": "assistant", "content": turn.text})
            items += [
                {"type": "function_call", "call_id": i, "name": n, "arguments": a}
                for i, n, a in turn.calls
            ]
        elif turn.kind == "results":
            items += [
                {"type": "function_call_output", "call_id": i, "output": t}
                for i, t in turn.results
            ]
        else:
            parts: list[dict[str, Any]] = (
                [{"type": "input_text", "text": turn.text}] if turn.text else []
            )
            for media, url in turn.files:
                parts.append(
                    {"type": "input_file", "filename": "attachment.pdf", "file_data": url}
                    if media == "application/pdf" else
                    {"type": "input_image", "image_url": url}
                )
            items.append({"role": "user", "content": parts})
    return items


def response_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Tool definitions of the Messages API's shape as Responses functions."""
    return [
        {
            "type": "function", "name": t["name"], "description": t.get("description", ""),
            "parameters": t.get("input_schema") or {"type": "object", "properties": {}},
            "strict": False,
        }
        for t in tools
    ]


# --- the models ---------------------------------------------------------------

class _OpenAIModel:
    """What both APIs' models share: the client, the settings, how a failed
    call is reported."""

    own_key = False

    def __init__(
        self, client: openai.AsyncOpenAI, *, provider: str, base_url: str | None, model: str,
        effort: str | None, max_tokens: int, timeout_seconds: float,
    ) -> None:
        """
        Args:
            client: An API client for the provider's key and address
                (core/openai_provider.py)
            provider: `openai` or `custom`
            base_url: A `custom` server's address
            model: The model to ask
            effort: The reasoning effort to ask for; None sends none
            max_tokens: Output tokens of one turn, reasoning included
            timeout_seconds: How long the stream may stay silent
        """
        self._client = client.with_options(timeout=timeout_seconds, max_retries=2)
        self.provider = provider
        self.base_url = base_url
        self.model = model
        self._effort = effort
        self._max_tokens = max_tokens

    def _unavailable(self, exc: openai.OpenAIError) -> ModelUnavailable:
        """A failed call as ModelUnavailable, the server's words without key
        material."""
        if isinstance(exc, openai.RateLimitError):
            return ModelUnavailable("rate_limited", str(exc.status_code))
        if isinstance(exc, openai.APIStatusError):
            body = exc.body
            message = body.get("message") if isinstance(body, dict) else None
            said = scrubbed(message if isinstance(message, str) else None, self._client.api_key)
            if isinstance(exc, openai.AuthenticationError | openai.PermissionDeniedError):
                return ModelUnavailable("auth", str(exc.status_code), said)
            reason = "overloaded" if exc.status_code >= 500 else "rejected"
            return ModelUnavailable(reason, f"{exc.status_code} {exc.message}", said)
        if isinstance(exc, openai.APIError) and not isinstance(exc, openai.APIConnectionError):
            # An error the server sent inside the stream.
            return ModelUnavailable(
                "rejected", exc.message, scrubbed(exc.message, self._client.api_key),
            )
        return ModelUnavailable("connection", type(exc).__name__)

    def _no_tokens(self, model: str) -> TokenUsage:
        """Zero tokens for an answer that carried no counts, said in the log."""
        logger.warning(
            "Assistant answer carried no token counts; the call is recorded as zero tokens",
            extra={"provider": self.provider, "model": model},
        )
        return TokenUsage()


class ChatCompletionsModel(_OpenAIModel):
    """The Chat Completions API, streamed: a `custom` provider's server."""

    def _request(
        self, system: str, tools: list[dict[str, Any]], messages: list[dict[str, Any]],
        allow_tools: bool,
    ) -> dict[str, Any]:
        """The request of one turn. The output budget goes as `max_tokens`,
        which compatible servers know, and the effort as an extra field, as
        the other tasks send it (core/structured_llm.py)."""
        request: dict[str, Any] = {
            "model": self.model,
            "messages": chat_messages(system, messages),
            "max_tokens": self._max_tokens,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if tools:
            request["tools"] = chat_tools(tools)
            if not allow_tools:
                request["tool_choice"] = "none"
        if self._effort:
            request["extra_body"] = {"reasoning_effort": self._effort}
        return request

    async def reply(
        self, *, system: str, tools: list[dict[str, Any]], messages: list[dict[str, Any]],
        on_text: TextSink | None = None, allow_tools: bool = True,
    ) -> ModelReply:
        """See ChatModel.reply."""
        text = ""
        refused = False
        calls: dict[int, list[str]] = {}
        finish: str | None = None
        tokens: TokenUsage | None = None
        answered_by = self.model
        try:
            stream = await self._client.chat.completions.create(
                **self._request(system, tools, messages, allow_tools),
            )
            async for chunk in stream:
                answered_by = chunk.model or answered_by
                if chunk.usage is not None:
                    tokens = from_chat_completions(chunk)
                for choice in chunk.choices:
                    delta = choice.delta
                    finish = choice.finish_reason or finish
                    refused = refused or bool(getattr(delta, "refusal", None))
                    if delta.content:
                        text += delta.content
                        if on_text is not None:
                            await on_text(text)
                    for call in delta.tool_calls or []:
                        slot = calls.setdefault(call.index, ["", "", ""])
                        slot[0] = slot[0] or (call.id or "")
                        if call.function is not None:
                            slot[1] += call.function.name or ""
                            slot[2] += call.function.arguments or ""
        except openai.OpenAIError as exc:
            raise self._unavailable(exc) from exc
        ordered = [(s[0], s[1], s[2]) for _, s in sorted(calls.items())]
        return ModelReply(
            content=_blocks(text, ordered),
            stop_reason=_stop_reason(
                cut_off=finish == "length", refused=refused or finish == "content_filter",
                calls=bool(ordered),
            ),
            tokens=tokens or self._no_tokens(answered_by),
            model=answered_by,
        )


class ResponsesModel(_OpenAIModel):
    """The Responses API, streamed and stateless (nothing stored at
    OpenAI): the `openai` provider."""

    def _request(
        self, system: str, tools: list[dict[str, Any]], messages: list[dict[str, Any]],
        allow_tools: bool,
    ) -> dict[str, Any]:
        """The request of one turn."""
        request: dict[str, Any] = {
            "model": self.model,
            "instructions": system,
            "input": response_input(messages),
            "max_output_tokens": self._max_tokens,
            "store": False,
            "stream": True,
        }
        if tools:
            request["tools"] = response_tools(tools)
            if not allow_tools:
                request["tool_choice"] = "none"
        if self._effort:
            request["reasoning"] = {"effort": self._effort}
        return request

    async def reply(
        self, *, system: str, tools: list[dict[str, Any]], messages: list[dict[str, Any]],
        on_text: TextSink | None = None, allow_tools: bool = True,
    ) -> ModelReply:
        """See ChatModel.reply."""
        streamed = ""
        final: Any = None
        try:
            stream = await self._client.responses.create(
                **self._request(system, tools, messages, allow_tools),
            )
            async for event in stream:
                if event.type == "response.output_text.delta":
                    streamed += event.delta
                    if on_text is not None:
                        await on_text(streamed)
                elif event.type in ("response.completed", "response.incomplete",
                                    "response.failed"):
                    final = event.response
                elif event.type == "error":
                    raise ModelUnavailable(
                        "rejected", str(event.code), scrubbed(event.message, self._client.api_key),
                    )
        except openai.OpenAIError as exc:
            raise self._unavailable(exc) from exc
        if final is None:
            raise ModelUnavailable("connection", "the answer ended without a response")
        if final.status == "failed":
            error = final.error
            raise ModelUnavailable(
                "overloaded" if error is not None and error.code == "server_error" else "rejected",
                str(error.code if error is not None else "failed"),
                scrubbed(error.message if error is not None else None, self._client.api_key),
            )
        texts: list[str] = []
        calls: list[tuple[str, str, str]] = []
        refused = False
        for item in final.output:
            if item.type == "message":
                for part in item.content:
                    if part.type == "output_text":
                        texts.append(part.text)
                    elif part.type == "refusal":
                        refused = True
            elif item.type == "function_call":
                calls.append((item.call_id, item.name, item.arguments))
        reason = final.incomplete_details.reason if final.incomplete_details else None
        return ModelReply(
            content=_blocks("".join(texts), calls),
            stop_reason=_stop_reason(
                cut_off=reason == "max_output_tokens",
                refused=refused or reason == "content_filter", calls=bool(calls),
            ),
            tokens=from_responses(final) if final.usage else self._no_tokens(str(final.model)),
            model=str(final.model or self.model),
        )

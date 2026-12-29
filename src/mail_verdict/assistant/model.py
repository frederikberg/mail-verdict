"""
The model a chat talks to: one turn of the conversation at a time.

A ChatModel takes the frozen system prompt, the tool definitions and the
conversation so far, and answers with the content blocks of one assistant
turn, its stop reason and its token counts. The blocks come back exactly as
they are to be sent again on the next call (assistant_model_messages stores
them verbatim), thinking blocks included.

Three implementations:

- AnthropicChatModel: the Messages API, streamed. Thinking is adaptive with
  `effort` from the settings; a thinking block whose conversation changed
  (a new system prompt after an upgrade, the web search tool switched on) is
  dropped by the API rather than failing the call; a refusal is retried
  server-side on the provider's fallback model; the system prompt and the
  conversation are cached.
- ResponsesModel and ChatCompletionsModel (compatible.py): OpenAI's
  Responses API for `openai`, Chat Completions for a `custom` server; each
  translates the conversation into its API's shape and the answer back
  into blocks.
- FakeChatModel: answers from a script, records every request. For tests,
  and for the `fake` provider, where it answers every message with one
  sentence saying it is a stand-in.

Tool definitions are in the Messages API's shape (name, description,
input_schema), plus the provider's own web search tool when web lookup is
on; that is the one dialect the assistant speaks, and the shape the
conversation is stored in whichever provider answered it.
"""

from __future__ import annotations

import copy
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

import anthropic

from mail_verdict.core.provider_address import provider_address
from mail_verdict.settings.credentials import get_provider_credential_repo
from mail_verdict.usage.tokens import TokenUsage, from_anthropic

# Thinking blocks bound to an earlier system prompt or tool set are dropped
# rather than failing the call (thinking.block_binding below).
THINKING_BINDING_BETA = "thinking-binding-controls-2026-08-01"
# A refusal is retried by the API on the provider's fallback model.
FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Searches are billed per search and counted against no allowance: at most
# this many in one request.
WEB_SEARCH_TOOL: dict[str, Any] = {
    "type": "web_search_20260209", "name": "web_search", "max_uses": 5,
}
APP_NOTE_PREFIX = "[From the app, not the person]"
# The providers reached through OpenAI's APIs (compatible.py); every other
# provider name but `fake` is Anthropic's.
OPENAI_COMPATIBLE = frozenset({"openai", "custom"})
# The one key of a tool call's input when the model's arguments were not a
# JSON object: it holds the arguments as the model wrote them, and the loop
# answers the call with an error instead of running it.
INVALID_ARGUMENTS = "_arguments_not_json"
# An API key or a masked hint of one, as providers echo them in errors.
_KEY_SHAPED = re.compile(r"\b(?:sk|key)-[\w*.-]{4,}", re.IGNORECASE)


def provider_said(exc: anthropic.APIStatusError, key: str | None) -> str | None:
    """The provider's explanation of a refused call, without key material."""
    return scrubbed(exc.api_message, key)


def scrubbed(said: str | None, key: str | None) -> str | None:
    """A provider's error message with the key and anything key-shaped taken
    out; None for an empty one."""
    if not said:
        return None
    if key:
        said = said.replace(key, "[key]")
    return _KEY_SHAPED.sub("[key]", said)


def searches_web(settings: dict[str, Any]) -> bool:
    """Whether the assistant offers the provider's web search: switched on,
    and a provider that has one (not an OpenAI-compatible server)."""
    return bool(settings["web_lookup_enabled"]) and (
        str(settings["provider"]).lower() not in OPENAI_COMPATIBLE
    )

TextSink = Callable[[str], Awaitable[None]]


class ModelUnavailable(Exception):
    """The model could not be reached or refused the request as a whole
    (rate limit, overload, a bad key, a connection failure). `reason` is one
    of `rate_limited`, `overloaded`, `auth`, `rejected`, `connection`;
    `provider_said` is the provider's own explanation of a refused key or
    request, with anything key-shaped taken out."""

    def __init__(self, reason: str, detail: str = "", provider_said: str | None = None) -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.provider_said = provider_said


class AssistantUnavailable(Exception):
    """No model can answer: `reason` is an UnavailableReason of the API
    (`provider_unsupported`, `no_provider_key`), or `not_agreed`."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ModelReply:
    """One assistant turn.

    Attributes:
        content: Its content blocks, as they are to be sent back
        stop_reason: `end_turn`, `tool_use`, `pause_turn`, `max_tokens`,
            `refusal` (or another the provider adds)
        tokens: What the call was billed for
        model: The model that answered (the fallback's, after a refusal)
    """

    content: list[dict[str, Any]]
    stop_reason: str
    tokens: TokenUsage
    model: str


class ChatModel(Protocol):
    """A model the assistant can hold a conversation with. `own_key` is
    whether it is billed to the person's own key (assistant/own_key.py);
    `base_url` is a `custom` provider's server address, None otherwise."""

    provider: str
    base_url: str | None
    model: str
    own_key: bool

    async def reply(
        self, *, system: str, tools: list[dict[str, Any]], messages: list[dict[str, Any]],
        on_text: TextSink | None = None, allow_tools: bool = True,
    ) -> ModelReply:
        """
        One assistant turn.

        Args:
            system: The system prompt; the same for every call of a chat
            tools: Tool definitions; the same for every call of a chat
            messages: The conversation so far
            on_text: Called with the whole text so far while it grows
            allow_tools: False forbids tool calls for this turn (a summary)

        Raises:
            ModelUnavailable: The call failed as a whole
        """
        ...


def replayable(content: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    The blocks of a turn as they may be sent back.

    After a fallback mid-answer the API wants, before the last `fallback`
    block, only the text and the paired server-tool blocks of the declined
    attempt: its thinking, its tool calls and an unpaired server tool call
    are left out, and the `fallback` block stays where it was. Everything
    after it is kept. A turn without a fallback is unchanged.
    """
    boundary = max(
        (index for index, block in enumerate(content) if block.get("type") == "fallback"),
        default=None,
    )
    if boundary is None:
        return content
    answered = {
        block.get("tool_use_id") for block in content[:boundary]
        if str(block.get("type", "")).endswith("_tool_result")
    }
    kept: list[dict[str, Any]] = []
    for block in content[:boundary]:
        kind = block.get("type")
        if kind == "text" or str(kind).endswith("_tool_result"):
            kept.append(block)
        elif kind == "server_tool_use" and block.get("id") in answered:
            kept.append(block)
    return kept + content[boundary:]


def placed(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    The conversation with every mid-conversation `system` message where the
    Messages API accepts one: last, or followed by an assistant turn. One
    that is followed by another user message instead -- its call failed or
    was stopped before an answer came -- joins the user message before it
    as a text block marked as the app's. The stored conversation is left as
    it is; the same input always gives the same request.
    """
    out: list[dict[str, Any]] = []
    for index, message in enumerate(messages):
        following = messages[index + 1]["role"] if index + 1 < len(messages) else None
        if message["role"] != "system" or following in (None, "assistant") or not out:
            out.append(message)
            continue
        text = message["content"] if isinstance(message["content"], str) else "\n".join(
            str(b.get("text", "")) for b in message["content"]
        )
        note = {"type": "text", "text": f"{APP_NOTE_PREFIX} {text}"}
        before = out[-1]
        if before["role"] != "user":
            out.append({"role": "user", "content": [note]})
            continue
        content = before["content"]
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else list(content)
        out[-1] = {**before, "content": [*blocks, note]}
    return out


class AnthropicChatModel:
    """The Messages API."""

    provider = "anthropic"
    base_url: str | None = None

    def __init__(
        self, client: anthropic.AsyncAnthropic, *, model: str, effort: str, max_tokens: int,
        timeout_seconds: float, web_lookup: bool, own_key: bool = False,
    ) -> None:
        """
        Args:
            client: An API client (core/anthropic_provider.py)
            model: The model to ask
            effort: output_config.effort
            max_tokens: Output tokens of one turn, thinking included
            timeout_seconds: How long the stream may stay silent
            web_lookup: Offer the provider's web search tool
            own_key: The client holds the person's own key
        """
        self._client = client.with_options(timeout=timeout_seconds, max_retries=2)
        self.model = model
        self.own_key = own_key
        self._effort = effort
        self._max_tokens = max_tokens
        self._web_lookup = web_lookup

    async def reply(
        self, *, system: str, tools: list[dict[str, Any]], messages: list[dict[str, Any]],
        on_text: TextSink | None = None, allow_tools: bool = True,
    ) -> ModelReply:
        """See ChatModel.reply."""
        all_tools = [*tools, WEB_SEARCH_TOOL] if self._web_lookup else list(tools)
        request: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self._max_tokens,
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": placed(messages),
            "thinking": {
                "type": "adaptive",
                "block_binding": {"prefix_mismatch_behavior": "drop_block"},
            },
            "output_config": {"effort": self._effort},
            "cache_control": {"type": "ephemeral"},
            "fallbacks": "default",
            "betas": [THINKING_BINDING_BETA, FALLBACK_BETA],
        }
        if all_tools:
            request["tools"] = all_tools
            if not allow_tools:
                request["tool_choice"] = {"type": "none"}
        try:
            async with self._client.beta.messages.stream(**request) as stream:
                async for event in stream:
                    if event.type == "text" and on_text is not None:
                        await on_text(event.snapshot)
                message = await stream.get_final_message()
        except anthropic.RateLimitError as exc:
            raise ModelUnavailable("rate_limited", str(exc.status_code)) from exc
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as exc:
            raise ModelUnavailable(
                "auth", str(exc.status_code), provider_said(exc, self._client.api_key),
            ) from exc
        except anthropic.APIStatusError as exc:
            reason = "overloaded" if exc.status_code >= 500 else "rejected"
            raise ModelUnavailable(
                reason, f"{exc.status_code} {exc.message}",
                provider_said(exc, self._client.api_key),
            ) from exc
        except anthropic.APIConnectionError as exc:
            raise ModelUnavailable("connection", type(exc).__name__) from exc
        content = [block.model_dump(mode="json", exclude_none=True) for block in message.content]
        return ModelReply(
            content=replayable(content),
            stop_reason=str(message.stop_reason or "end_turn"),
            tokens=from_anthropic(message),
            model=str(message.model),
        )


ScriptStep = ModelReply | Callable[[list[dict[str, Any]]], ModelReply]


@dataclass
class FakeChatModel:
    """
    A model that answers from a script, in order, and records every request.

    Each step is a ModelReply, or a function of the messages that returns
    one. Requests are recorded as the provider would receive them
    (placed()). With the script used up, every further turn is `fallback_text`.
    Text is reported to `on_text` once, whole.

    Attributes:
        script: The answers still to give
        requests: Every request made, as {"system", "tools", "messages",
            "allow_tools"}, deep-copied
        fallback_text: The answer once the script is used up
    """

    script: list[ScriptStep] = field(default_factory=list)
    requests: list[dict[str, Any]] = field(default_factory=list)
    fallback_text: str = (
        "This is a stand-in for the assistant: no model is set up, so nothing was read "
        "and nothing was changed."
    )
    provider: str = "fake"
    base_url: str | None = None
    model: str = "fake"
    own_key: bool = False

    async def reply(
        self, *, system: str, tools: list[dict[str, Any]], messages: list[dict[str, Any]],
        on_text: TextSink | None = None, allow_tools: bool = True,
    ) -> ModelReply:
        """See ChatModel.reply."""
        messages = placed(messages)
        self.requests.append(copy.deepcopy({
            "system": system, "tools": tools, "messages": messages, "allow_tools": allow_tools,
        }))
        if self.script:
            step = self.script.pop(0)
            reply = step(messages) if callable(step) else step
        else:
            reply = fake_text(self.fallback_text)
        text = "\n\n".join(b["text"] for b in reply.content if b.get("type") == "text")
        if text and on_text is not None:
            await on_text(text)
        return reply


def fake_text(text: str, *, input_tokens: int = 100, output_tokens: int = 10) -> ModelReply:
    """A scripted turn that ends with `text`."""
    return ModelReply(
        content=[{"type": "text", "text": text}], stop_reason="end_turn",
        tokens=TokenUsage(input=input_tokens, output=output_tokens), model="fake",
    )


def fake_tool_calls(
    *calls: tuple[str, str, dict[str, Any]], text: str = "", input_tokens: int = 100,
) -> ModelReply:
    """A scripted turn calling tools: each call is (id, name, input)."""
    content: list[dict[str, Any]] = [{"type": "text", "text": text}] if text else []
    content += [
        {"type": "tool_use", "id": call_id, "name": name, "input": arguments}
        for call_id, name, arguments in calls
    ]
    return ModelReply(
        content=content, stop_reason="tool_use",
        tokens=TokenUsage(input=input_tokens, output=20), model="fake",
    )


async def build_model(settings: dict[str, Any], user_id: uuid.UUID) -> ChatModel:
    """
    The model the `assistant` settings name. On Anthropic it is billed to
    the person's own key where they stored one (assistant/own_key.py), else
    to the instance's; an OpenAI-compatible provider always uses the
    instance's key, and a person's own key is not read.

    Args:
        settings: The `assistant` settings category
        user_id: Whose chat it answers

    Raises:
        AssistantUnavailable: The provider is one the chat does not speak
            (or `custom` without a server address), no key is configured
            for it, or the person has not agreed to its address. Their own key
            needs no agreement: they chose where it goes
    """
    from mail_verdict.assistant import own_key
    from mail_verdict.core.anthropic_provider import (
        get_anthropic_client,
        get_personal_anthropic_client,
    )
    from mail_verdict.database.connection import get_db_connection

    provider = str(settings["provider"]).lower()
    if provider == "fake":
        return FakeChatModel()
    if provider in OPENAI_COMPATIBLE:
        model = await _compatible_model(provider, settings)
        await _require_agreement(provider, settings, user_id)
        return model
    if provider != "anthropic":
        raise AssistantUnavailable("provider_unsupported")
    personal = await own_key.stored_key(get_db_connection(), user_id)
    if personal is not None:
        client: anthropic.AsyncAnthropic | None = get_personal_anthropic_client(personal)
    else:
        client = get_anthropic_client(await get_provider_credential_repo().resolve_key("anthropic"))
    if client is None:
        raise AssistantUnavailable("no_provider_key")
    if personal is None:
        await _require_agreement(provider, settings, user_id)
    return AnthropicChatModel(
        client,
        model=str(settings["model"]),
        effort=str(settings["reasoning_effort"]),
        max_tokens=int(settings["max_tokens"]),
        timeout_seconds=float(settings["call_timeout_seconds"]),
        web_lookup=searches_web(settings),
        own_key=personal is not None,
    )


async def _require_agreement(
    provider: str, settings: dict[str, Any], user_id: uuid.UUID,
) -> None:
    from mail_verdict.database.connection import get_db_connection
    from mail_verdict.settings.agreements import agreed_by

    address = provider_address(provider, settings.get("base_url"))
    if address not in await agreed_by(get_db_connection(), user_id):
        raise AssistantUnavailable("not_agreed")


async def _compatible_model(provider: str, settings: dict[str, Any]) -> ChatModel:
    """The model of an `openai` or `custom` provider, on the instance's key
    for that provider."""
    from mail_verdict.assistant.compatible import ChatCompletionsModel, ResponsesModel
    from mail_verdict.core.openai_provider import get_assistant_openai_client

    base_url = settings.get("base_url") if provider == "custom" else None
    if provider == "custom" and not base_url:
        # Without its address the key would go to api.openai.com.
        raise AssistantUnavailable("provider_unsupported")
    key = await get_provider_credential_repo().resolve_key(provider)
    if not key:
        raise AssistantUnavailable("no_provider_key")
    effort = settings.get("reasoning_effort")
    kind = ResponsesModel if provider == "openai" else ChatCompletionsModel
    return kind(
        get_assistant_openai_client(key, base_url),
        provider=provider,
        base_url=base_url,
        model=str(settings["model"]),
        effort=str(effort) if effort else None,
        max_tokens=int(settings["max_tokens"]),
        timeout_seconds=float(settings["call_timeout_seconds"]),
    )

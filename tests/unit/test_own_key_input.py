"""A person's own key: one with whitespace inside is refused before the
provider is asked, and the provider is not asked more often than the
configured rate."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from mail_verdict.api import assistant
from mail_verdict.api.assistant_schemas import AssistantKeyUpdate
from mail_verdict.assistant import own_key


@pytest.fixture()
def route(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """put_assistant_key on an Anthropic instance with the provider check and
    the store stubbed; returns the stubs."""
    check, store = AsyncMock(), AsyncMock()
    monkeypatch.setattr(own_key, "check_key", check)
    monkeypatch.setattr(own_key, "store_key", store)
    monkeypatch.setattr(
        assistant, "_settings", lambda _u: {"provider": "anthropic", "model": "m"},
    )
    monkeypatch.setattr(assistant, "_key_status", AsyncMock())
    monkeypatch.setattr(assistant, "get_db_connection", MagicMock())
    monkeypatch.setattr(
        assistant, "get_config",
        lambda: SimpleNamespace(assistant=SimpleNamespace(own_key_checks_per_minute=2)),
    )
    own_key._recent_checks.clear()
    return SimpleNamespace(check=check, store=store)


async def _put(key: str, user: uuid.UUID | None = None) -> object:
    scope = MagicMock()
    scope.require_user.return_value = user or uuid.uuid4()
    return await assistant.put_assistant_key(AssistantKeyUpdate(key=key), scope)  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["sk-ant-abc\ndef", "sk-ant-abc def", "sk-ant-abc\x00def"])
async def test_a_key_with_whitespace_or_control_characters_is_refused_unasked(
    route: SimpleNamespace, key: str,
) -> None:
    response = await _put(key)

    assert response.status_code == 422  # type: ignore[attr-defined]
    assert json.loads(response.body) == {"detail": "key_refused", "provider_said": None}  # type: ignore[attr-defined]
    route.check.assert_not_awaited()
    route.store.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_person_past_the_rate_is_refused_and_another_is_not(
    route: SimpleNamespace,
) -> None:
    user, other = uuid.uuid4(), uuid.uuid4()
    await _put("sk-ant-one", user)
    await _put("sk-ant-two", user)

    with pytest.raises(HTTPException) as refused:
        await _put("sk-ant-three", user)
    await _put("sk-ant-four", other)

    assert refused.value.status_code == 429
    assert refused.value.detail == "rate_limited"
    assert route.check.await_count == 3

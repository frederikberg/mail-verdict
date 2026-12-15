"""The provider notice is pending until the person has acknowledged the
provider the instance uses now, not merely some provider once."""

from __future__ import annotations

import pytest

from mail_verdict.api.assistant import _provider_notice_pending


def _settings(acknowledged: str = "", legacy: bool = False) -> dict[str, object]:
    return {
        "provider_notice_acknowledged_provider": acknowledged,
        "provider_notice_acknowledged": legacy,
    }


@pytest.mark.parametrize(
    ("settings", "provider", "pending"),
    [
        (_settings(), "Anthropic", True),
        (_settings("Anthropic"), "Anthropic", False),
        (_settings("Anthropic"), "OpenAI", True),
        (_settings("OpenAI"), "mail.example.org", True),
        (_settings("mail.example.org"), "mail.example.org", False),
        (_settings(legacy=True), "Anthropic", False),
        (_settings(legacy=True), "OpenAI", True),
        (_settings("OpenAI", legacy=True), "OpenAI", False),
        (_settings(), None, False),
    ],
)
def test_notice_pending_until_the_current_provider_is_acknowledged(
    settings: dict[str, object], provider: str | None, pending: bool,
) -> None:
    assert _provider_notice_pending(settings, provider) is pending

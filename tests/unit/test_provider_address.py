"""Which address a provider setting stands for: what a person is asked about."""

from __future__ import annotations

import pytest

from mail_verdict.core.anthropic_provider import get_anthropic_client
from mail_verdict.core.openai_provider import get_assistant_openai_client, get_openai_client
from mail_verdict.core.provider_address import provider_address


@pytest.mark.parametrize(
    ("base_url", "address"),
    [
        ("https://ai.example.org/v1", "ai.example.org"),
        ("https://AI.Example.org:443/other/v9", "ai.example.org"),
        ("https://ai.example.org:8443/v1", "ai.example.org:8443"),
        ("http://ai.example.org/v1", "http://ai.example.org"),
        ("http://10.0.0.5:11434/v1", "http://10.0.0.5:11434"),
        # The company it is, whatever the setting is called.
        ("https://api.openai.com/v1", "api.openai.com"),
        # Spellings that look like a company they are not.
        ("https://api.openai.com@evil.example/v1", "evil.example"),
        ("https://api.openai.com.evil.example/v1", "api.openai.com.evil.example"),
        ("https://api.\u043epenai.com/v1", "api.xn--penai-iye.com"),
    ],
)
def test_the_address_is_the_host_the_request_goes_to(base_url: str, address: str) -> None:
    assert provider_address("custom", base_url) == address
    client = get_openai_client("key", base_url)
    assert client is not None
    assert client.base_url.raw_host.decode() == address.removeprefix("http://").split(":")[0]


def test_the_environment_cannot_send_a_known_provider_somewhere_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", "https://elsewhere.example/v1")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://elsewhere.example")
    for provider, client in (
        ("openai", get_openai_client("another-key")),
        ("openai", get_assistant_openai_client("another-key", None)),
        ("anthropic", get_anthropic_client("another-key")),
    ):
        assert client is not None
        assert client.base_url.host == provider_address(provider)

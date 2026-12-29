"""
Where a call to an AI provider goes, as an address a person can agree to.

An address is the host the request is sent to, with its port when it is not the
usual one and `http://` in front when it is not encrypted on the way. It is read
from what the client is built with, never from the provider's name, so that a
`custom` provider at another host is another address and a `custom` provider at
api.openai.com is OpenAI. The path is no part of it: it says which account or
product of the same company is used, which means nothing to the person asked.
"""

from __future__ import annotations

import httpx

# Given to the SDK clients explicitly: left to themselves they take another
# address from the environment, which nobody would have been asked about.
OPENAI_BASE_URL = "https://api.openai.com/v1"
ANTHROPIC_BASE_URL = "https://api.anthropic.com"

# How the companies behind known addresses are called. Going by the address,
# since only that says who receives the mail.
_NAMES = {
    "api.openai.com": "OpenAI",
    "api.anthropic.com": "Anthropic",
    "api.infomaniak.com": "Infomaniak",
}


def provider_address(provider: str, base_url: str | None = None) -> str | None:
    """
    The address a provider setting stands for.

    Args:
        provider: "openai", "anthropic", "custom" or "fake"
        base_url: The compatible server's address, for "custom"

    Returns:
        The address, or None where nothing leaves the server: the keyless
        stand-in, and a "custom" provider without an address
    """
    provider = provider.lower()
    if provider == "openai":
        base_url = OPENAI_BASE_URL
    elif provider == "anthropic":
        base_url = ANTHROPIC_BASE_URL
    elif provider != "custom" or not base_url:
        return None
    # Read with the library that makes the request, so that no spelling of an
    # address means one host here and another there.
    url = httpx.URL(base_url)
    host = url.raw_host.decode("ascii").lower().rstrip(".")
    if ":" in host:
        host = f"[{host}]"
    port = "" if url.port is None else f":{url.port}"
    return f"{'' if url.scheme == 'https' else f'{url.scheme}://'}{host}{port}"


def provider_name(address: str) -> str | None:
    """The company behind an address, if it is a known one."""
    return _NAMES.get(address)

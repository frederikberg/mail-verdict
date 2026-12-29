"""
Anthropic client cache.

Holds one lazily-built AsyncAnthropic client, rebuilt only when the caller
hands in a different API key than the one it was built with. Callers
resolve the key fresh on every use (see settings/credentials.py) so a
rotated key takes effect on the next call rather than the next restart;
this module exists only to avoid rebuilding the underlying HTTP client on
every single message when the key hasn't changed.

A client goes to the address the person agreed to and nowhere else: the address is
given explicitly, and no redirect is followed.

A person's own key for their assistant chats (assistant/own_key.py) is held by
the client made for one use of it and by nothing here: it is sealed for them,
and is not to stay behind once they are locked.
"""

from __future__ import annotations

from anthropic import AsyncAnthropic, DefaultAsyncHttpxClient

from mail_verdict.core.provider_address import ANTHROPIC_BASE_URL

# Only the classify stage uses this client, against pipeline_runs' lease
# (120s by default -- see pipeline/runner.py and settings/defaults.py's
# "pipeline" category). Half that lease leaves room for a heartbeat to
# still land and for the row to be written back before the lease would
# otherwise expire. The SDK's own retries are turned off in favour of the
# app's single, already-jittered retry layer (core/structured_llm.py,
# core/retry.py) -- two independent retry loops would only stack latency
# on top of each other without adding safety.
REQUEST_TIMEOUT_SECONDS = 60.0

_client: AsyncAnthropic | None = None
_client_key: str | None = None
# Whose connections the clients of people's own keys use.
_keyless: AsyncAnthropic | None = None


def get_anthropic_client(api_key: str | None) -> AsyncAnthropic | None:
    """
    Get a client for the given API key, rebuilding only if the key changed.

    Args:
        api_key: The resolved Anthropic API key, or None if none is configured

    Returns:
        A client, or None if api_key is falsy
    """
    global _client, _client_key
    if not api_key:
        _client = None
        _client_key = None
        return None
    if _client is None or api_key != _client_key:
        _client = AsyncAnthropic(
            api_key=api_key, base_url=ANTHROPIC_BASE_URL,
            timeout=REQUEST_TIMEOUT_SECONDS, max_retries=0,
            http_client=DefaultAsyncHttpxClient(follow_redirects=False),
        )
        _client_key = api_key
    return _client


def get_personal_anthropic_client(api_key: str) -> AsyncAnthropic:
    """A client for one person's own key. It borrows the connections of a
    client that knows no key, so it is cheap to make for each use and the key
    is kept nowhere: it goes with whatever asked for it."""
    global _keyless
    if _keyless is None:
        _keyless = AsyncAnthropic(
            api_key="none", base_url=ANTHROPIC_BASE_URL,
            timeout=REQUEST_TIMEOUT_SECONDS, max_retries=0,
            http_client=DefaultAsyncHttpxClient(follow_redirects=False),
        )
    return _keyless.copy(api_key=api_key)


def reset_anthropic_provider() -> None:
    """Reset the cached clients. Useful for testing and shutdown."""
    global _client, _client_key, _keyless
    _client = None
    _client_key = None
    _keyless = None

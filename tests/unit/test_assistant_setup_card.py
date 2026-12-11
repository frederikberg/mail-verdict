"""
A failed sign-in's reason, read from the error texts PostIMAP actually
writes: these strings were captured from its test image against Dovecot,
an unknown host, a closed port and an unreachable DAV server.
"""

from __future__ import annotations

import pytest

from mail_verdict.assistant.setup.card import classify


@pytest.mark.parametrize(
    ("state_error", "reason"),
    [
        ("Command failed", "auth"),
        ("getaddrinfo ENOTFOUND imap.nonexistent.invalid", "host_not_found"),
        ("connect ECONNREFUSED 172.24.0.4:993", "refused"),
        ("fetch failed", "refused"),
    ],
)
def test_observed_errors_get_their_reason(state_error: str, reason: str) -> None:
    assert classify(state_error, "host").reason == reason


def test_nothing_reported_within_the_wait_is_a_timeout() -> None:
    assert classify(None, "imap.example.com", timed_out=True).reason == "timeout"

"""What a DAV account's free-text error is read as: a refused sign-in is said
only where the text says so, so a password is never asked for over an
outage or an error nobody recognises."""

from __future__ import annotations

import pytest

from mail_verdict.api.dav_accounts import state_problem


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        ("401 Unauthorized", "sign_in_refused"),
        ("PROPFIND returned 403", "sign_in_refused"),
        ("Forbidden", "sign_in_refused"),
        ("Authentication failed for alex", "sign_in_refused"),
        ("fetch failed", "unreachable"),
        ("connect ECONNREFUSED 10.0.0.4:443", "unreachable"),
        ("getaddrinfo ENOTFOUND dav.example.org", "unreachable"),
        ("The operation timed out", "unreachable"),
        # What a refused sign-in reads as when the server's text carries no status.
        ("Could not discover current-user-principal", "account_not_found"),
        ("Request failed with 4011 items pending", "unknown"),
        ("500 Internal Server Error", "unknown"),
        (None, "unknown"),
    ],
)
def test_an_error_is_read_by_what_its_words_say(error: str | None, expected: str) -> None:
    assert state_problem("error", error) == expected


@pytest.mark.parametrize("state", ["created", "syncing", "active", "disabled"])
def test_a_state_that_is_no_error_has_no_problem_whatever_its_text(state: str) -> None:
    assert state_problem(state, "401 Unauthorized") is None

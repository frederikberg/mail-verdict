"""What a DAV account's error is told as: a refused sign-in is said only where
PostIMAP names one, so a password is never asked for over an outage or a
failure nobody can place."""

from __future__ import annotations

import pytest

from mail_verdict.api.dav_accounts import state_problem


@pytest.mark.parametrize(
    ("error_class", "expected"),
    [
        ("sign_in_refused", "sign_in_refused"),
        ("host_unreachable", "unreachable"),
        ("timeout", "unreachable"),
        ("server_refused", "unknown"),
        ("a_class_of_a_later_release", "unknown"),
        (None, "unknown"),
    ],
)
def test_only_a_named_refusal_blames_the_sign_in(error_class: str | None, expected: str) -> None:
    assert state_problem("error", error_class) == expected


@pytest.mark.parametrize("state", ["created", "syncing", "active", "locked", "disabled"])
def test_a_state_that_is_no_error_has_no_problem_whatever_failed_before(state: str) -> None:
    assert state_problem(state, "sign_in_refused") is None

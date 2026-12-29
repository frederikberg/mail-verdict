"""The orders list filter: typos are forgiven in words, never in addresses."""

from mail_verdict.orders import matching

_TEXTS = ("Audiophonics", "Amplifier board — shipped", "Sent to mara@example.com")


def _found(query: str) -> bool:
    return matching.matches(matching.tokens(query), _TEXTS)


def test_every_token_has_to_be_found_in_any_order_and_a_typo_still_finds() -> None:
    assert _found("shipped, audiophonics")
    assert _found("audiophonic amplifer")
    assert not _found("audiophonics refund")


def test_an_address_matches_literally_only() -> None:
    assert _found("mara@example.com")
    assert not _found("maro@example.com")

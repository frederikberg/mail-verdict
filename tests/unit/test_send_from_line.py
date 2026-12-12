"""
The From an identity sends as. PostIMAP's composer parses it and encodes
the header itself, so a name arrives quoted where it needs to be and never
pre-encoded (which would reach the recipient encoded twice).
"""

from __future__ import annotations

from email.utils import parseaddr

from mail_verdict.api.identities import from_line


def test_a_name_with_a_comma_or_a_quote_survives_parsing() -> None:
    for name in ("Berg, Frederik", 'Say "hi"', "Dr. No"):
        assert parseaddr(from_line("a@example.com", name)) == (name, "a@example.com")


def test_no_name_is_the_bare_address() -> None:
    assert from_line("a@example.com", None) == "a@example.com"
    assert from_line("a@example.com", "  ") == "a@example.com"


def test_a_non_ascii_name_is_left_for_the_composer_to_encode() -> None:
    assert from_line("j@example.com", "Jürgen Müller") == "Jürgen Müller <j@example.com>"


def test_a_line_break_in_a_name_cannot_reach_the_header() -> None:
    assert "\n" not in from_line("a@example.com", "Anna\r\nBcc: x@example.com")

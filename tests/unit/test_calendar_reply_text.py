"""The sentence an organizer reads in the mail carrying a guest's answer."""

import pytest

from mail_verdict.api.calendar_events import _reply_text


@pytest.mark.parametrize(("partstat", "sentence"), [
    ("accepted", "anna@example.com has accepted the invitation."),
    ("declined", "anna@example.com has declined the invitation."),
    ("tentative", "anna@example.com has tentatively accepted the invitation."),
])
def test_each_answer_reads_as_a_sentence(partstat: str, sentence: str) -> None:
    """Every answer a guest can give reads as English, the tentative one included."""
    assert _reply_text("anna@example.com", partstat, None) == sentence


def test_the_note_follows_the_answer() -> None:
    """A note is set apart from the answer, which keeps its wording."""
    text = _reply_text("anna@example.com", "tentative", "  Might be late  ")
    assert text == "anna@example.com has tentatively accepted the invitation.\n\nMight be late"

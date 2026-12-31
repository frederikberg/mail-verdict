"""
The upgrade from version 10 writes what PostIMAP 2 would have written for the
same mail. The cases are PostIMAP's own (its tests/unit/mime-parsing.test.ts):
both implementations have to answer them alike.
"""

from __future__ import annotations

import json
import uuid
from typing import Any, cast

import pytest

from mail_verdict.seal.codec import msg_key_content
from upgrade.from_v10.plan import MessageKeys, media_type, secret_owners, snippet_of


@pytest.mark.parametrize(("text", "first"), [
    (
        "________________________________\nVon: Anna <anna@example.com>\nGesendet: Montag\n"
        "An: Ben\nBetreff: Zug\n\nWir nehmen den um acht.",
        "Wir nehmen den um acht.",
    ),
    (
        "---------- Forwarded message ---------\r\nFrom: A <a@x.org>\r\nDate: Mon\r\n"
        "Subject: Hi\r\n\r\nSee   you\r\nthere",
        "See you there",
    ),
    ("View this email in your browser\n(https://x.org/1)\nBig news", "Big news"),
    ("To be honest: no.\nReally", "To be honest: no. Really"),
    ("From: only a header", "From: only a header"),
    ("  \n\n", ""),
    (None, ""),
])
def test_the_first_words_of_a_message(text: str | None, first: str) -> None:
    assert snippet_of(text) == first


def test_the_first_words_end_after_200_characters_not_inside_one() -> None:
    assert snippet_of("a" * 199 + "😀" + "b" * 50) == "a" * 199 + "😀"


@pytest.mark.parametrize(("stated", "stored"), [
    ("Application/PDF; name=x.pdf", "application/pdf"),
    ("text/calendar", "text/calendar"),
    ("Anna's holiday pictures", "application/octet-stream"),
    ("", "application/octet-stream"),
    (None, "application/octet-stream"),
])
def test_a_kind_of_file(stated: str | None, stored: str) -> None:
    assert media_type(stated) == stored


def test_a_row_about_a_mail_that_is_gone_keeps_the_key_that_mail_had() -> None:
    """A verdict outlives its mail. It recorded the sender, so its key is the
    one the mail would have again if it came back."""
    account = uuid.uuid4()
    content, certain = MessageKeys().content(account, "<gone@example.org>", None, "a@x.org")
    assert certain
    assert content == msg_key_content("<gone@example.org>", "a@x.org", None, None, None)
    # Without a sender the key stands for the row alone, and that is said.
    assert MessageKeys().content(account, "<gone@example.org>", None, None)[1] is False


@pytest.mark.asyncio
async def test_a_rule_password_goes_to_the_people_whose_rules_name_exactly_it() -> None:
    owner, other = uuid.uuid4(), uuid.uuid4()
    rules = {
        owner: {"Authorization": "Bearer {{secret:home}}"},
        other: {"X-Token": "{{secret:home_token}}", "Authorization": "Bearer {{oauth:client}}"},
    }

    class Old:
        """The two queries' answers."""

        async def all(self, query: str) -> list[dict[str, Any]]:
            if "FROM secrets" in query:
                return [{"name": n} for n in ("home", "home_token", "client", "unused")]
            return [
                {"user_id": person, "document": json.dumps({"headers": headers})}
                for person, headers in rules.items()
            ]

    names, people = await secret_owners(cast(Any, Old()), owner)
    assert set(zip(names, people, strict=True)) == {
        ("home", owner), ("home_token", other), ("client", other), ("unused", owner),
    }

"""
A person's day across all services: mail arrives, is listed and read, one is
sent, everything is restarted and it goes on without a device; after a power
cut it takes one unlock.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from tests.e2e.helpers import unique_email, wait_for_mailpit_message
from tests.setup.mail_delivery import build_eml
from tests.setup.stack import Person, Stack


@pytest.fixture(scope="module")
def ada(stack: Stack) -> Iterator[Person]:
    """Somebody unlocked whose sends leave at once."""
    person = stack.person("ada")
    changed = person.client.put("/api/settings/outbox", json={"data": {"undo_send_seconds": 0}})
    assert changed.status_code == 200, changed.text
    yield person
    # The other modules' people were in the power cut too.
    stack.unlock_everybody()


class Mailbox:
    """One mailbox of hers, from outside and from the app."""

    def __init__(self, stack: Stack, person: Person) -> None:
        self.stack, self.person, self.address = stack, person, unique_email("ada")
        self.arrives("Tulips on Friday", "They open at ten.")
        self.account = person.add_mailbox(self.address)

    def arrives(self, subject: str, body: str) -> None:
        """Somebody writes to her."""
        self.stack.deliver(build_eml(
            sender="Bo Lind <bo@example.com>", recipient=self.address, subject=subject,
            body=body, message_id=f"<{uuid.uuid4()}@example.com>",
        ), self.address)

    def listed(self, subject: str) -> dict[str, Any]:
        """The row of a mail in her list, once it is there."""
        def row() -> dict[str, Any] | None:
            answer = self.person.client.get(f"/api/accounts/{self.account['id']}/messages")
            assert answer.status_code == 200, f"{answer.status_code} {answer.text}"
            return next((m for m in answer.json()["messages"] if m["subject"] == subject), None)

        return self.stack.wait_for(row, description=f"{subject!r} in the list", timeout_s=60)

    def reads(self, subject: str) -> dict[str, Any]:
        """The mail itself."""
        answer = self.person.client.get(f"/api/messages/{self.listed(subject)['id']}")
        assert answer.status_code == 200, f"{answer.status_code} {answer.text}"
        opened: dict[str, Any] = answer.json()
        return opened

    def sends(self, subject: str) -> None:
        """She writes one; it reaches the other side and her Sent folder."""
        answer = self.person.client.post("/api/outbox", json={
            "account_id": self.account["id"], "kind": "send", "to": ["bo@example.com"],
            "subject": subject, "body_text": "See you there.",
        })
        assert answer.status_code == 201, f"{answer.status_code} {answer.text}"
        arrived = wait_for_mailpit_message(self.stack.mailpit_url, subject, timeout_s=30)
        assert arrived["From"]["Address"] == self.address
        assert self.listed(subject)["from_addr"]


@pytest.mark.timeout(600)
def test_a_day_goes_on_through_an_update_and_a_power_cut(stack: Stack, ada: Person) -> None:
    mail = Mailbox(stack, ada)
    assert mail.reads("Tulips on Friday")["body_text"].strip() == "They open at ten."
    mail.arrives("Bring a vase", "The blue one.")
    assert mail.reads("Bring a vase")["body_text"].strip() == "The blue one."
    mail.sends("On my way")

    stack.restart_everything()
    # The first request is answered: no device had a part in it.
    assert ada.client.get("/api/accounts").status_code == 200
    assert mail.listed("On my way")
    mail.arrives("Which gate?", "North or south?")
    assert mail.reads("Which gate?")["body_text"].strip() == "North or south?"
    mail.sends("North")

    stack.lock_everybody()
    locked: httpx.Response = ada.client.get(f"/api/accounts/{mail.account['id']}/messages")
    assert (locked.status_code, locked.json()) == (423, {"detail": "locked"})
    mail.arrives("While you were out", "Nothing urgent.")
    time.sleep(3)
    assert ada.client.get("/api/accounts").status_code == 423
    ada.unlock()
    assert mail.reads("While you were out")["body_text"].strip() == "Nothing urgent."

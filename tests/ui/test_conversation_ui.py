"""
A conversation of several mails in the reader: what is unread is unfolded and
counts as read once it was on the screen, and all of it can be filed at once.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from playwright.sync_api import Locator, Page, expect

from tests.setup.stack import Stack
from tests.ui.helpers import SeededMailbox, mail_row, seed_mailbox, select_account, wait_for

_LONG = "\n".join(f"Line {n} about the fence." for n in range(80))


@pytest.fixture()
def garden(stack: Stack) -> SeededMailbox:
    """Four mails of one conversation, the newest first: a long unread one, a
    read one, and two further unread ones, the last far below."""
    thread, now = uuid.uuid4(), datetime.now(UTC)
    return seed_mailbox(stack, f"Garden {uuid.uuid4().hex[:6]}", [
        {
            "subject": "Garden plan", "thread_id": thread, "is_seen": is_seen,
            "from_addr": f"{name} <{name.lower()}@example.com>", "to_addrs": ["me@example.com"],
            "body_text": body, "snippet": name, "received_at": now - timedelta(hours=age),
        } for age, (name, is_seen, body) in enumerate([
            ("Ben", False, "Short."), ("Anna", True, "Seen before."), ("Cara", False, _LONG),
            ("Dan", False, "The first one."),
        ])
    ], folders=("Trash",))


def _unread(client: httpx.Client, box: SeededMailbox) -> set[str]:
    listed = client.get(
        f"/api/accounts/{box.account_id}/messages",
        params={"folder_id": box.inbox_id, "threaded": "false"},
    ).json()["messages"]
    names = dict(zip(box.message_ids, ("Ben", "Anna", "Cara", "Dan"), strict=True))
    return {names[m["id"]] for m in listed if not m["is_seen"]}


def _part(page: Page, box: SeededMailbox, number: int) -> Locator:
    return page.locator(
        f'[data-testid="thread-message"][data-message-id="{box.message_ids[number]}"]',
    )


def test_unread_mails_are_unfolded_and_read_once_they_were_on_the_screen(
    page: Page, app_server: str, api_client: httpx.Client, garden: SeededMailbox,
) -> None:
    page.goto(app_server)
    select_account(page, {"id": garden.account_id, "name": garden.name})
    mail_row(page, garden.message_ids[0]).click()
    is_open = [_part(page, garden, n).locator("[aria-expanded]") for n in range(4)]
    for number, count in enumerate((1, 0, 1, 1)):
        expect(is_open[number]).to_have_count(count, timeout=15_000)

    # Dan's mail lies far below what fits on the screen.
    page.wait_for_timeout(2500)
    assert _unread(api_client, garden) == {"Dan"}
    _part(page, garden, 3).scroll_into_view_if_needed()
    page.wait_for_timeout(2500)
    assert _unread(api_client, garden) == set()
    # Read meanwhile, it does not fold under the eyes of whoever reads it.
    expect(is_open[3]).to_have_count(1)


def test_a_whole_conversation_is_deleted_at_once_and_comes_back(
    page: Page, app_server: str, api_client: httpx.Client, garden: SeededMailbox,
) -> None:
    api_client.patch(
        f"/api/folders/{garden.folders['Trash']}/prefs", json={"special_use_override": "trash"},
    ).raise_for_status()
    page.goto(app_server)
    select_account(page, {"id": garden.account_id, "name": garden.name})
    row = mail_row(page, garden.message_ids[0])
    row.click()
    page.get_by_role("button", name="More actions").click()
    with page.expect_response("**/bulk-action") as answered:
        page.get_by_role("menuitem", name="Delete conversation").click()
    assert answered.value.json()["success"], answered.value.text()
    expect(row).to_have_count(0)

    def left() -> int:
        return len(api_client.get(
            f"/api/accounts/{garden.account_id}/messages",
            params={"folder_id": garden.inbox_id, "threaded": "false"},
        ).json()["messages"])

    expect(page.get_by_text("Conversation moved to Trash")).to_be_visible()
    assert left() == 0
    page.get_by_role("button", name="Undo", exact=True).click()
    expect(row).to_have_count(1, timeout=15_000)
    wait_for(lambda: left() == 4 or None, description="all four to be back")

"""
What a person writes is there again, whichever way they left it: Undo after
Send, closing, another page, the browser's Back, a reload, the next mail, a
server that does not answer or gives a mail up, on a computer and a phone.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from playwright.sync_api import Browser, Page, Route, expect

from mail_verdict.database.models import Outbox, SyncNotification
from tests.setup.stack import Stack
from tests.ui.helpers import (
    SeededMailbox,
    arrive,
    create_account,
    mail_row,
    seed,
    seed_mailbox,
    select_account,
    wait_for,
    wait_for_mailpit_message,
)

_NOW = datetime.now(UTC)


@pytest.fixture(scope="module")
def account(api_client: httpx.Client) -> dict[str, Any]:
    return create_account(api_client, "unsent")


@pytest.fixture(scope="module")
def letters(stack: Stack) -> SeededMailbox:
    """A mailbox with two mails to answer."""
    return seed_mailbox(stack, f"Letters {uuid.uuid4().hex[:6]}", [
        {
            "subject": subject, "from_addr": f"{name} <{name.lower()}@example.com>",
            "to_addrs": ["me@example.com"], "message_id": f"<{uuid.uuid4()}@example.com>",
            "body_text": "What do you think?", "is_seen": True,
            "received_at": _NOW - timedelta(minutes=minutes),
        } for minutes, subject, name in ((1, "Garden plan", "Ben"), (2, "Kitchen", "Anna"))
    ])


@pytest.fixture()
def phone(browser: Browser) -> Iterator[Page]:
    context = browser.new_context(
        viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True,
    )
    yield context.new_page()
    context.close()


def _body(page: Page) -> Any:
    return page.get_by_test_id("mail-editor-body")


def _reads(page: Page, text: str) -> None:
    """The composer holds the text. Its editor is loaded when first opened."""
    expect(_body(page)).to_contain_text(text, timeout=20_000)


def _compose(page: Page, *, to: str = "", subject: str = "", text: str) -> None:
    page.get_by_role("button", name="Compose", exact=True).last.click()
    dialog = page.get_by_role("dialog")
    if to:
        dialog.get_by_role("combobox", name="To", exact=True).fill(to)
        page.keyboard.press("Enter")
    if subject:
        dialog.get_by_role("textbox", name="Subject", exact=True).fill(subject)
    _body(page).click()
    page.keyboard.type(text)
    _reads(page, text)


def _reply(page: Page, app_server: str, letters: SeededMailbox, text: str) -> None:
    _open_letter(page, app_server, letters)
    page.get_by_role("button", name="Reply", exact=True).click()
    expect(_body(page)).to_be_focused(timeout=20_000)
    page.keyboard.type(text)
    _reads(page, text)


def _open_letter(page: Page, app_server: str, letters: SeededMailbox) -> None:
    page.goto(app_server)
    select_account(page, {"id": letters.account_id, "name": letters.name})
    mail_row(page, letters.message_ids[0]).click()


def _continue(page: Page, app_server: str, named: str, text: str) -> None:
    """The start of another day: the mail is offered by name, and goes on."""
    page.goto(app_server)
    row = page.get_by_role("listitem").filter(has_text=named)
    expect(row).to_have_count(1, timeout=15_000)
    row.get_by_role("button", name="Continue").click()
    _reads(page, text)


def test_a_send_that_was_undone_survives_closing_and_a_reload(
    page: Page, app_server: str, account: dict[str, Any],
) -> None:
    page.goto(app_server)
    select_account(page, account)
    _compose(page, to="bo@example.com", subject="Undone", text="Pulled back in time.")
    page.get_by_role("dialog").get_by_role("button", name="Send", exact=True).click()
    page.get_by_role("button", name="Undo", exact=True).click()
    _reads(page, "Pulled back in time.")
    page.keyboard.press("Escape")
    expect(page.get_by_role("dialog")).to_have_count(0)
    _continue(page, app_server, "bo@example.com", "Pulled back in time.")


def test_a_reply_left_for_another_page_or_mail_is_offered_by_name(
    page: Page, app_server: str, letters: SeededMailbox,
) -> None:
    _reply(page, app_server, letters, "A long answer to Ben.")
    # Looking something up asks nothing and costs nothing.
    mail_row(page, letters.message_ids[1]).click()
    expect(_body(page)).to_have_count(0)
    mail_row(page, letters.message_ids[0]).click()
    page.get_by_role("button", name="Reply", exact=True).click()
    _reads(page, "A long answer to Ben.")
    expect(_body(page)).to_be_focused(timeout=20_000)
    page.keyboard.type(" And more.")
    page.get_by_role("link", name="Contacts").click()
    page.wait_for_url(re.compile("/contacts"))
    _continue(page, app_server, "Reply to Ben", "A long answer to Ben. And more.")


def test_the_browsers_back_keeps_a_reply(
    page: Page, app_server: str, letters: SeededMailbox,
) -> None:
    _reply(page, app_server, letters, "Before going back.")
    page.go_back()
    expect(_body(page)).to_have_count(0)
    _continue(page, app_server, "Reply to Ben", "Before going back.")


def test_one_mail_never_replaces_another(
    page: Page, app_server: str, account: dict[str, Any],
) -> None:
    page.goto(app_server)
    select_account(page, account)
    _compose(page, to="first@example.com", text="The first, long one.")
    page.reload()
    _compose(page, to="second@example.com", text="The second.")
    page.reload()
    for named, text in (("first@", "The first, long one."), ("second@", "The second.")):
        _continue(page, app_server, named, text)
        page.reload()


def test_a_half_typed_recipient_and_a_file_come_back(
    page: Page, app_server: str, account: dict[str, Any],
) -> None:
    page.goto(app_server)
    select_account(page, account)
    _compose(page, subject="Papers", text="See the file.")
    page.locator('input[type="file"]').first.set_input_files(
        {"name": "plan.pdf", "mimeType": "application/pdf", "buffer": b"%PDF-1.4"},
    )
    to = page.get_by_role("combobox", name="To", exact=True)
    to.click()
    page.keyboard.type("somebo")
    page.wait_for_timeout(1500)
    page.reload()
    _continue(page, app_server, "Papers", "See the file.")
    dialog = page.get_by_role("dialog")
    expect(dialog.get_by_text("plan.pdf")).to_be_visible()
    expect(dialog.get_by_role("combobox", name="To", exact=True)).to_have_value("somebo")
    expect(dialog.get_by_role("alert")).to_have_count(0)


def test_deleting_one_on_purpose_can_be_undone_and_ends_it(
    page: Page, app_server: str, account: dict[str, Any],
) -> None:
    page.goto(app_server)
    select_account(page, account)
    _compose(page, to="gone@example.com", text="Not worth it.")
    page.keyboard.press("Escape")
    page.get_by_role("button", name="Discard", exact=True).click()
    page.get_by_role("button", name="Undo", exact=True).click()
    row = page.get_by_test_id("unsent-mails").get_by_role("listitem").filter(has_text="gone@")
    expect(row).to_be_visible()
    row.get_by_role("button", name="Delete").click()
    expect(row).to_have_count(0)
    page.reload()
    expect(page.get_by_role("button", name="Compose", exact=True)).to_be_visible()
    page.wait_for_timeout(1000)
    expect(row).to_have_count(0)


def test_a_server_that_does_not_answer_costs_nothing(
    page: Page, app_server: str, account: dict[str, Any],
) -> None:
    page.goto(app_server)
    select_account(page, account)
    _compose(page, to="later@example.com", text="Written on the train.")
    page.route("**/api/outbox", lambda route: route.abort())
    dialog = page.get_by_role("dialog")
    dialog.get_by_role("button", name="Send", exact=True).click()
    expect(dialog.get_by_role("alert")).to_contain_text("not reachable. Your text is kept")
    dialog.get_by_role("button", name="Keep for later").click()
    page.unroute("**/api/outbox")
    _continue(page, app_server, "later@example.com", "Written on the train.")


@pytest.mark.parametrize(
    ("error_class", "asks"), [("server_refused", False), ("unconfirmed", True)],
)
def test_a_mail_the_server_gave_up_opens_and_goes_out_again(
    page: Page, app_server: str, stack: Stack, api_client: httpx.Client,
    account: dict[str, Any], mailpit_http_url: str, error_class: str, asks: bool,
) -> None:
    subject = f"Given up {uuid.uuid4().hex[:8]}"
    outbox_id, account_id = uuid.uuid4(), uuid.UUID(account["id"])
    seed(stack, Outbox(
        id=outbox_id, account_id=account_id, kind="send", status="dead",
        error="The server said no", error_class=error_class,
        draft={
            "from": account["email"], "to": ["bo@example.com"], "subject": subject,
            "body_text": "Every word of it.", "body_html": "<p>Every word of it.</p>",
        },
    ), account=account)
    seed(stack, SyncNotification(
        account_id=account_id, outbox_id=outbox_id, action="send", error="The server said no",
        error_class=error_class, detail={"subject": subject, "to": ["bo@example.com"]},
    ), account=account)

    page.goto(app_server)
    notice = page.get_by_test_id("unsent-notice").filter(has_text=subject)
    notice.get_by_role("button", name="Open", exact=True).click()
    _reads(page, "Every word of it.")
    page.get_by_role("dialog").get_by_role("button", name="Send", exact=True).click()
    if asks:
        assert wait_for_none(api_client, account, subject)
        page.get_by_role("button", name="Send again").click()
    expect(page.get_by_role("dialog")).to_have_count(0, timeout=15_000)
    wait_for_mailpit_message(mailpit_http_url, subject)
    page.reload()
    expect(page.get_by_role("button", name="Compose", exact=True)).to_be_visible()
    expect(notice).to_have_count(0)


@pytest.mark.parametrize(
    ("error_class", "asks"), [("sign_in_refused", False), ("unconfirmed", True)],
)
def test_a_repeat_answered_with_a_message_given_up_keeps_the_mail(
    page: Page, app_server: str, account: dict[str, Any], mailpit_http_url: str,
    error_class: str, asks: bool,
) -> None:
    """The first try reached the server, its answer did not reach the page, and
    the server has given the message up since: Send repeats the same request."""
    subject = f"Repeated {uuid.uuid4().hex[:8]}"
    keys: list[str] = []

    def answer(route: Route) -> None:
        body = route.request.post_data_buffer or b""
        found = re.search(rb'"idempotency_key":\s*"([^"]+)"', body)
        assert route.request.method == "POST" and found
        keys.append(found.group(1).decode())
        if len(keys) == 1:
            route.abort()
        elif keys[-1] == keys[0]:
            now = datetime.now(UTC).isoformat()
            route.fulfill(json={
                "id": str(uuid.uuid4()), "account_id": account["id"], "kind": "send",
                "status": "dead", "to": ["bo@example.com"], "cc": None, "bcc": None,
                "subject": subject, "error": "535 no", "error_class": error_class,
                "headline": None, "attachments": [], "created_at": now, "updated_at": now,
            })
        else:
            route.continue_()

    page.goto(app_server)
    select_account(page, account)
    _compose(page, to="bo@example.com", subject=subject, text="Word for word.")
    page.route("**/api/outbox", answer)
    dialog = page.get_by_role("dialog").filter(has=_body(page))
    send = dialog.get_by_role("button", name="Send", exact=True)
    send.click()
    expect(dialog.get_by_role("alert")).to_contain_text("not reachable")
    send.click()
    expect(dialog.get_by_role("alert")).to_contain_text(
        "may have been sent already" if asks else "the mail server refused the password",
    )
    _reads(page, "Word for word.")
    page.reload()
    page.get_by_role("listitem").filter(has_text="bo@example.com").filter(
        has_text=subject,
    ).get_by_role("button", name="Continue").click()
    _reads(page, "Word for word.")
    send.click()
    if asks:
        assert len(keys) == 2
        page.get_by_role("button", name="Send again").click()
    expect(page.get_by_role("dialog")).to_have_count(0, timeout=15_000)
    assert len(set(keys)) == 2
    wait_for_mailpit_message(mailpit_http_url, subject)


@pytest.mark.parametrize("edits", [False, True])
def test_a_mail_changed_after_a_lost_answer_is_neither_lost_nor_sent_twice(
    page: Page, app_server: str, account: dict[str, Any], mailpit_http_url: str, edits: bool,
) -> None:
    """The server took the first try and its answer never reached the page."""
    subject = f"Changed {uuid.uuid4().hex[:8]}"

    def sent() -> list[dict[str, Any]]:
        found = httpx.get(f"{mailpit_http_url}/api/v1/search", params={"query": subject}).json()
        messages: list[dict[str, Any]] = found["messages"]
        return messages

    def lose_the_answer(route: Route) -> None:
        assert route.fetch().status == 201
        route.abort()

    page.goto(app_server)
    select_account(page, account)
    _compose(page, to="bo@example.com", subject=subject, text="First version.")
    page.route("**/api/outbox", lose_the_answer, times=1)
    dialog = page.get_by_role("dialog").filter(has=_body(page))
    send = dialog.get_by_role("button", name="Send", exact=True)
    send.click()
    expect(dialog.get_by_role("alert")).to_contain_text("not reachable")
    if not edits:
        # The same request once more: done, and one mail.
        send.click()
        expect(page.get_by_role("dialog")).to_have_count(0, timeout=15_000)
        wait_for_mailpit_message(mailpit_http_url, subject)
        assert len(sent()) == 1
        return

    _body(page).click()
    page.keyboard.press("Control+End")
    page.keyboard.type(" And a second thought.")
    send.click()
    expect(dialog.get_by_role("alert")).to_contain_text("without your latest changes")
    _reads(page, "And a second thought.")
    wait_for_mailpit_message(mailpit_http_url, subject)
    [only] = sent()
    assert "second thought" not in only["Snippet"]

    page.reload()
    page.get_by_role("listitem").filter(has_text=subject).get_by_role(
        "button", name="Continue",
    ).click()
    _reads(page, "And a second thought.")
    expect(dialog.get_by_role("note")).to_contain_text("second message")
    send.click()
    page.get_by_role("button", name="Send second message").click()
    expect(page.get_by_role("dialog")).to_have_count(0, timeout=15_000)
    wait_for(lambda: len(sent()) == 2, description="the second message")
    assert any("second thought" in m["Snippet"] for m in sent())


def wait_for_none(client: httpx.Client, account: dict[str, Any], subject: str) -> bool:
    """Whether nothing went out while the question stands."""
    rows = client.get("/api/outbox", params={"account_id": account["id"]}).json()
    return [r["status"] for r in rows if r["subject"] == subject] == ["dead"]


def test_changes_to_a_draft_are_there_on_opening_it_again(
    page: Page, app_server: str, api_client: httpx.Client, account: dict[str, Any],
) -> None:
    subject = f"Draft {uuid.uuid4().hex[:8]}"
    api_client.post("/api/outbox", json={
        "account_id": account["id"], "kind": "draft", "subject": subject, "body_text": "Saved.",
        "body_html": "<p>Saved.</p>",
    }).raise_for_status()

    def saved() -> str | None:
        api_client.post(f"/api/accounts/{account['id']}/sync")
        folders = api_client.get(f"/api/accounts/{account['id']}/folders").json()
        drafts = next((f["id"] for f in folders if f["special_use"] == "drafts"), None)
        found = api_client.get(
            f"/api/accounts/{account['id']}/messages", params={"folder_id": drafts},
        ).json()["messages"] if drafts else []
        return next((m["id"] for m in found if m["subject"] == subject), None)

    draft_id = wait_for(saved, description="the draft on the server")
    page.goto(app_server)
    select_account(page, account)
    page.get_by_role("button", name=re.compile("^Drafts")).first.click()
    mail_row(page, draft_id).click()
    expect(_body(page)).to_be_focused(timeout=20_000)
    page.keyboard.type(" Not saved yet.")
    page.wait_for_timeout(300)
    page.get_by_role("link", name="Contacts").click()
    page.wait_for_url(re.compile("/contacts"))
    page.goto(app_server)
    select_account(page, account)
    page.get_by_role("button", name=re.compile("^Drafts")).first.click()
    mail_row(page, draft_id).click()
    _reads(page, "Saved. Not saved yet.")


def test_the_compose_window_opens_on_a_phone(
    phone: Page, app_server: str, account: dict[str, Any],
) -> None:
    phone.goto(app_server)
    phone.get_by_role("button", name="Compose", exact=True).click()
    expect(phone.get_by_role("combobox", name="To", exact=True)).to_be_visible()
    phone.keyboard.type("bo@example.com")
    phone.keyboard.press("Enter")
    _body(phone).click()
    phone.keyboard.type("From the phone.")
    phone.get_by_role("dialog").get_by_role("button", name="Send", exact=True).click()
    phone.get_by_role("button", name="Undo", exact=True).click()
    _reads(phone, "From the phone.")


def test_writing_needs_no_mouse(
    page: Page, app_server: str, api_client: httpx.Client, account: dict[str, Any],
    letters: SeededMailbox, stack: Stack, mailpit_http_url: str,
) -> None:
    """The first letters go to To, Enter takes whoever stands first, and
    Ctrl+Enter sends."""
    name = f"Quill{uuid.uuid4().hex[:6]}"
    arrive(stack, letters, {
        "subject": "Hello", "from_addr": f"{name} <{name.lower()}@example.com>",
        "message_id": f"<{uuid.uuid4()}@example.com>", "received_at": _NOW,
    })
    wait_for(
        lambda: api_client.post(
            "/api/contacts/search", json={"q": name, "recent": True},
        ).json() or None,
        description="the suggestion",
    )
    page.goto(app_server)
    select_account(page, account)
    page.get_by_role("button", name="Compose", exact=True).click()
    expect(page.get_by_role("combobox", name="To", exact=True)).to_be_focused(timeout=20_000)
    page.keyboard.type(name)
    page.keyboard.press("Enter")
    chip = page.locator(f'[data-recipient-chip="{name.lower()}@example.com"]')
    expect(chip).to_be_visible(timeout=15_000)
    subject = f"By hand {uuid.uuid4().hex[:8]}"
    page.keyboard.press("Tab")
    page.get_by_role("textbox", name="Subject", exact=True).fill(subject)
    _body(page).click()
    page.keyboard.type("Done.")
    page.keyboard.press("Control+Enter")
    expect(page.get_by_role("dialog")).to_have_count(0)
    wait_for_mailpit_message(mailpit_http_url, subject)


def test_an_event_and_a_contact_left_half_typed_come_back(page: Page, app_server: str) -> None:
    page.goto(f"{app_server}/calendar")
    page.get_by_role("button", name="New event").click()
    page.get_by_label("Title").fill("Dentist")
    page.get_by_label("Description").fill("Bring the long list.")
    page.wait_for_timeout(300)
    page.reload()
    page.get_by_role("button", name="Open", exact=True).click()
    page.get_by_role("button", name="Continue", exact=True).click()
    expect(page.get_by_label("Description")).to_have_value("Bring the long list.")

    page.goto(f"{app_server}/contacts")
    page.get_by_role("button", name="New contact").first.click()
    page.get_by_label("First name").fill("Lena")
    page.go_back()
    page.goto(f"{app_server}/contacts")
    page.get_by_role("button", name="New contact").first.click()
    page.get_by_role("button", name="Continue", exact=True).click()
    expect(page.get_by_label("First name")).to_have_value("Lena")

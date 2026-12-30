"""
Getting into the mailbox: first set-up, a new browser, a borrowed computer, and
a server that lost everybody's keys while somebody was writing.

Every page here belongs to a browser of its own that brings a token and holds
its own cookies, unlike the rest of this layer, whose pages are let in by the
server under test.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import pytest
from playwright.sync_api import Browser, BrowserContext, Page, expect

from tests.setup.auth import TestIssuer, bearer
from tests.setup.mail_delivery import build_eml
from tests.setup.stack import Person, Stack
from tests.ui.helpers import wait_for_mailpit_message

_SOON_MS = 30_000
_KEY = re.compile(r"^([0-9A-Z]{5}-){4}[0-9A-Z]{5}$")


@pytest.fixture()
def new_browser(browser: Browser, app_server: str) -> Iterator[Any]:
    """Opens browsers nobody has used yet, signed in with a token."""
    opened: list[BrowserContext] = []

    def open_one(token: str, **options: Any) -> Page:
        context = browser.new_context(
            base_url=app_server, extra_http_headers=bearer(token), **options,
        )
        opened.append(context)
        page = context.new_page()
        page.goto("/")
        return page

    yield open_one
    for context in opened:
        context.close()


@pytest.fixture()
def ada(stack: Stack) -> Person:
    """Somebody whose phone is set up."""
    return stack.person(f"ada-{uuid.uuid4().hex[:8]}", email="ada@example.com", name="Ada")


def _approve(person: Person, digits: str) -> None:
    """Type the digits on the person's phone."""
    async def approve() -> None:
        phone = person.phone
        waiting = (await phone.call("GET", "/api/unlock/approvals")).json()
        assert len(waiting) == 1, waiting
        reply = await phone.call(
            "POST", f"/api/unlock/approvals/{waiting[0]['id']}/approve",
            {"digits": digits, **await phone.proof(waiting[0]["copy"])},
        )
        assert reply.status_code == 204, reply.text

    with ThreadPoolExecutor(1) as pool:
        pool.submit(asyncio.run, approve()).result()


def _let_in(person: Person, page: Page, *, visit: bool = False) -> None:
    """Go through "Approve on another device"."""
    expect(page.get_by_role("heading", name="New in this browser")).to_be_visible(timeout=_SOON_MS)
    if visit:
        page.get_by_text("No, just this visit").click()
    page.get_by_role("button", name="Approve on another device").click()
    digits = page.get_by_test_id("digits")
    expect(digits).to_be_visible(timeout=_SOON_MS)
    _approve(person, digits.inner_text().strip())
    expect(page.get_by_role("button", name="Compose")).to_be_visible(timeout=_SOON_MS)


def test_first_set_up_keeps_asking_until_the_mail_key_is_put_away(
    new_browser: Any, auth_issuer: TestIssuer,
) -> None:
    page = new_browser(auth_issuer.mint(f"new-{uuid.uuid4()}", email="mum@example.com"))
    key = page.get_by_test_id("mail-key")
    expect(key).to_have_text(_KEY, timeout=_SOON_MS)
    first = key.inner_text()
    go_on = page.get_by_role("button", name="Continue")
    expect(go_on).to_be_disabled()
    page.get_by_role("button", name="Copy", exact=True).click()
    expect(go_on).to_be_disabled()

    # The tab goes before the key was put away: the next one makes another key.
    context = page.context
    page.close()
    page = context.new_page()
    page.goto("/")
    key = page.get_by_test_id("mail-key")
    expect(key).to_have_text(_KEY, timeout=_SOON_MS)
    assert key.inner_text() != first

    with page.expect_download() as saved:
        page.get_by_role("button", name=re.compile("PDF")).click()
    # It says when it was made: an earlier one may lie beside it.
    assert re.fullmatch(
        r"MailVerdict Mail Key, \d{4}-\d\d-\d\d \d\d\.\d\d\.pdf", saved.value.suggested_filename,
    )
    # Saved is put away: the page may end before Continue, the key stays.
    page.reload()
    expect(page.get_by_role("button", name="Compose")).to_be_visible(timeout=_SOON_MS)


def test_a_new_browser_is_let_in_from_another_one_without_disturbing_what_is_typed(
    new_browser: Any, ada: Person,
) -> None:
    here = new_browser(ada.token)
    _let_in(ada, here)
    there = new_browser(ada.token)
    search = here.get_by_label("Search mail", exact=True).first
    search.click()
    here.keyboard.type("half a ")

    there.get_by_role("button", name="Approve on another device").click()
    digits = there.get_by_test_id("digits")
    expect(digits).to_be_visible(timeout=_SOON_MS)
    sheet = here.get_by_role("dialog", name="Let a device in?")
    expect(sheet).to_be_visible(timeout=_SOON_MS)
    here.keyboard.type("sentence")
    expect(search).to_have_value("half a sentence")

    right = digits.inner_text().strip()
    field = sheet.get_by_label("The two digits it shows")
    field.fill("11" if right != "11" else "12")
    field.press("Enter")
    expect(sheet.get_by_role("alert")).to_contain_text("not the digits")
    field.fill(right)
    field.press("Enter")

    expect(there.get_by_role("button", name="Compose")).to_be_visible(timeout=_SOON_MS)
    expect(sheet).not_to_be_visible(timeout=_SOON_MS)


def test_a_visit_leaves_nothing_behind(new_browser: Any, ada: Person) -> None:
    page = new_browser(ada.token)
    _let_in(ada, page, visit=True)
    kept = "() => Object.keys(localStorage).filter((key) => key.includes('@'))"
    assert page.evaluate(kept) == []
    cookies = [c for c in page.context.cookies() if c["name"].startswith("mv_")]
    assert cookies and all(c["expires"] == -1 for c in cookies), "they end with the browser"

    page.get_by_role("button", name="End visit").click()
    expect(page.get_by_text("This visit is over")).to_be_visible(timeout=_SOON_MS)
    assert page.evaluate("() => [Object.keys(sessionStorage), localStorage.length <= 1]") == [
        [], True,
    ]
    page.reload()
    expect(page.get_by_role("button", name="Compose")).not_to_be_visible(timeout=_SOON_MS)


def test_a_power_cut_under_an_open_composer_loses_nothing_and_shows_no_empty_mailbox(
    stack: Stack, new_browser: Any, ada: Person,
) -> None:
    address = f"ada-{uuid.uuid4().hex[:8]}@test.local"
    stack.deliver(build_eml(
        sender="bob@example.com", recipient=address, subject="Before the lights went out",
        message_id=f"<{uuid.uuid4()}@example.com>", body="Hello",
    ), address)
    ada.add_mailbox(address)
    page = new_browser(ada.token)
    _let_in(ada, page)
    row = page.get_by_test_id("mail-row")
    expect(row).to_have_count(1, timeout=_SOON_MS)
    # Every state the list goes through, not only the ones a check meets.
    page.evaluate("""() => {
        window.sawNoRow = false;
        new MutationObserver(() => {
            if (!document.querySelector('[data-testid="mail-row"]')) window.sawNoRow = true;
        }).observe(document.body, { childList: true, subtree: true });
    }""")
    page.get_by_role("button", name="Compose").click()
    to = page.get_by_role("combobox", name="To")
    to.fill("carol@example.com")
    to.press("Enter")
    page.get_by_placeholder("Subject").fill("Written in the dark")
    page.get_by_test_id("mail-editor-body").click()
    page.keyboard.type("Must not be lost")

    try:
        stack.lock_everybody()
        # Only this browser holds a way in that is awake.
        page.get_by_role("button", name="Send", exact=True).click()
        # The composer goes once the server took the mail, not while it is sent.
        expect(page.get_by_text("New Message")).to_have_count(0, timeout=90_000)
        expect(row).to_have_count(1)
        assert page.evaluate("() => window.sawNoRow") is False

        page.reload()
        expect(row).to_have_count(1, timeout=60_000)
    finally:
        stack.unlock_everybody()
    wait_for_mailpit_message(stack.mailpit_url, "Written in the dark")


def test_the_admin_sees_who_has_one_way_in_and_whose_key_the_server_holds(
    page: Page, app_server: str, api_client: httpx.Client, stack: Stack,
    auth_issuer: TestIssuer,
) -> None:
    one_way, child = (f"{name}-{uuid.uuid4().hex[:8]}" for name in ("solo", "child"))
    stack.person(one_way, email=f"{one_way}@example.com", name="Solo")
    token = auth_issuer.mint(child, email=f"{child}@example.com", name="Child")
    known = httpx.get(f"{app_server}/api/me", headers=bearer(token), verify=False).json()
    api_client.post(f"/api/admin/users/{known['user_id']}/custody").raise_for_status()

    page.goto(f"{app_server}/admin/users")
    rows = page.get_by_test_id("user-row")
    expect(rows.filter(has_text=child)).to_contain_text(
        "The server still holds a key to their mail", timeout=_SOON_MS,
    )
    # A phone and a Mail Key nobody has tried: one way in that is sure.
    expect(rows.filter(has_text=one_way)).to_contain_text("Only one way in")

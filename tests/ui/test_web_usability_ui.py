"""
What a person meets when they use the app by hand: a key acting on the mail
just read, the reader's controls at narrow widths, a calendar left open over
midnight.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from playwright.sync_api import Browser, Page, expect
from sqlalchemy import update

from mail_verdict.database.models import Folder
from tests.setup.stack import Stack
from tests.ui.helpers import in_database, mail_row, seed_mailbox, select_account

LONG_SUBJECT = "Quarterly maintenance window for the heating system and the lift " * 7


def _mails(count: int, **extra: object) -> list[dict[str, object]]:
    now = datetime.now(timezone.utc)
    return [
        {
            "subject": f"Letter number {i + 1}", "from_addr": f"writer{i + 1}@example.com",
            "received_at": now - timedelta(minutes=i + 1), "is_seen": True, **extra,
        }
        for i in range(count)
    ]


def _mailbox(stack: Stack, name: str, mails: list[dict[str, object]]):
    box = seed_mailbox(stack, name, mails, folders=["Trash"], active=True)

    async def mark_trash(session) -> None:
        await session.execute(
            update(Folder).where(Folder.id == box.folders["Trash"]).values(special_use="trash"),
        )

    in_database(stack, mark_trash)
    return box


def _open(page: Page, app_server: str, box) -> None:
    page.goto(app_server)
    select_account(page, {"name": box.name})
    expect(mail_row(page, box.message_ids[0])).to_be_visible(timeout=30_000)


def test_delete_after_reading_a_clicked_mail_removes_that_mail(
    page: Page, app_server: str, stack: Stack,
) -> None:
    box = _mailbox(stack, "keys@example.com", _mails(8))
    _open(page, app_server, box)

    page.keyboard.press("j")
    mail_row(page, box.message_ids[5]).locator('[data-slot="row-subject"]').click()
    expect(page.get_by_role("toolbar", name="Message actions")).to_be_visible()
    page.keyboard.press("Escape")
    page.keyboard.press("Delete")

    expect(mail_row(page, box.message_ids[5])).not_to_be_visible()
    expect(mail_row(page, box.message_ids[0])).to_be_visible(timeout=30_000)
    expect(page.get_by_text("Moved to Trash")).to_be_visible()


def _assert_toolbar_inside(page: Page) -> None:
    toolbar = page.get_by_role("toolbar", name="Message actions")
    expect(toolbar).to_be_visible()
    width = page.viewport_size["width"]
    for control in toolbar.locator("button, a").all():
        if not control.is_visible():
            continue
        box = control.bounding_box()
        name = control.get_attribute("aria-label")
        assert box is not None and box["x"] + box["width"] <= width, name


def test_every_reader_control_is_inside_a_half_width_window(
    page: Page, app_server: str, stack: Stack,
) -> None:
    box = _mailbox(stack, "half@example.com", _mails(2))
    page.set_viewport_size({"width": 1024, "height": 768})
    _open(page, app_server, box)

    mail_row(page, box.message_ids[0]).locator('[data-slot="row-subject"]').click()

    _assert_toolbar_inside(page)
    expect(page.get_by_role("button", name="Move to trash", exact=True).last).to_be_visible()


def test_a_long_subject_on_a_phone_leaves_the_mail_room(
    browser: Browser, app_server: str, stack: Stack,
) -> None:
    mails = _mails(1, subject=LONG_SUBJECT, body_text="Line\n" * 200)
    box = _mailbox(stack, "phone@example.com", mails)
    context = browser.new_context(
        viewport={"width": 393, "height": 659}, has_touch=True, is_mobile=True,
    )
    page = context.new_page()
    page.goto(app_server)
    expect(page.get_by_role("button", name="Compose")).to_be_visible()
    page.evaluate("id => window.history.pushState(null, '', `/?message=${id}`)", box.message_ids[0])

    thread = page.locator('[data-slot="reader-thread"]')
    expect(thread).to_be_visible(timeout=30_000)
    size = thread.bounding_box()
    assert size is not None and size["height"] > 400
    _assert_toolbar_inside(page)
    context.close()


def test_the_calendar_follows_the_date_past_midnight(page: Page, app_server: str) -> None:
    page.clock.install(time=datetime(2031, 3, 10, 23, 58))
    page.goto(f"{app_server}/calendar")
    page.get_by_role("tab", name="Day").click()
    title = page.get_by_test_id("calendar-toolbar-title")
    expect(title).to_contain_text("10 March 2031")

    page.clock.fast_forward("05:00")

    expect(title).to_contain_text("11 March 2031")
    page.get_by_role("button", name="New event").click()
    expect(page.get_by_label("Starts")).to_have_value("11.03.2031 01:00")

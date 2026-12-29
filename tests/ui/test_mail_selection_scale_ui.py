"""
Selection against a mailbox large enough that the client never holds
every row -- the scale the predicate/scope design exists for. Seeded
directly into the mirror rather than delivered over LMTP: LMTP
delivery at this scale would dominate the test's own runtime for no
reason related to what's under test here.
"""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import Page, Request, expect

from tests.setup.stack import Stack
from tests.ui.helpers import (
    SeededMailbox,
    arrive,
    mail_row,
    many_mails,
    seed_mailbox,
    select_account,
    unique_email,
)

# Comfortably past EAGER_REFETCH_MAX_PAGES (3 pages / ~150 rows) and past
# what a handful of scroll gestures would reach by accident, so "scroll
# far and back" genuinely exercises rows the client unloaded and reloaded.
_MAILBOX_SIZE = 1200


@pytest.fixture(scope="module")
def big_mailbox(stack: Stack) -> SeededMailbox:
    """A bare account with one folder holding `_MAILBOX_SIZE` messages."""
    return seed_mailbox(stack, unique_email("big-mailbox"), many_mails(_MAILBOX_SIZE))


def _open_big_mailbox(page: Page, app_server: str, mailbox: SeededMailbox) -> None:
    page.goto(app_server)
    select_account(page, {"name": mailbox.name})


class TestLargeMailboxSelectionUi:
    """One seeded mailbox, reused by every test below (module-scoped) --
    each test starts from a fresh page load, so the selection itself
    never carries over between them."""

    def test_select_all_deselect_two_scroll_far_and_back_keeps_them_unticked(
        self, page: Page, app_server: str, big_mailbox: SeededMailbox,
    ) -> None:
        """The one test that proves the whole design: a predicate
        selection plus two exclusions survives rows unmounting and
        remounting during a long scroll, because membership is
        re-derived from the predicate on every render rather than held
        per row."""
        message_ids = big_mailbox.message_ids
        # Newest-first: the list's own top row is the last-inserted message.
        top_id, second_id, third_id = message_ids[-1], message_ids[-2], message_ids[-3]

        _open_big_mailbox(page, app_server, big_mailbox)
        top_row = mail_row(page, top_id)
        expect(top_row).to_be_visible(timeout=15_000)

        # Predicate selection ("select every message") is only offered on
        # a flat list -- a threaded row is a conversation, not a message,
        # and this view defaults to threaded.
        page.get_by_role("switch", name="Group by conversation").click()

        top_row.hover()
        top_row.get_by_role("checkbox").click()
        page.get_by_role("button", name="Select", exact=True).click()
        page.get_by_role("menuitem", name="Every message in this folder", exact=True).click()

        expect(page.get_by_text(f"{_MAILBOX_SIZE} selected", exact=True)).to_be_visible(
            timeout=15_000,
        )

        second_row = mail_row(page, second_id)
        third_row = mail_row(page, third_id)
        # top_row's own checkbox click above happened before the predicate
        # existed (it was what started the selection) -- minting the
        # predicate resets included/excluded, so top_row is now selected
        # via the predicate itself, not an explicit include. Toggling it
        # again here is what actually excludes it.
        top_row.get_by_role("checkbox").click()
        second_row.get_by_role("checkbox").click()
        expect(third_row.get_by_role("checkbox")).to_be_checked()
        expect(top_row.get_by_role("checkbox")).not_to_be_checked()
        expect(second_row.get_by_role("checkbox")).not_to_be_checked()
        expect(page.get_by_text(f"{_MAILBOX_SIZE - 2} selected", exact=True)).to_be_visible()

        # Scroll far enough to unmount everything currently rendered, then
        # all the way back. Wheel rather than "j" keypresses -- far
        # cheaper for this distance, and virtua's onScroll listens to the
        # DOM's scroll event regardless of what triggered it.
        list_area = page.locator('[data-testid="mail-row"]').first
        list_area.hover()
        for _ in range(30):
            page.mouse.wheel(0, 4000)
        expect(top_row).not_to_be_visible()

        for _ in range(30):
            page.mouse.wheel(0, -4000)
        expect(top_row).to_be_visible(timeout=15_000)

        expect(top_row.get_by_role("checkbox")).not_to_be_checked()
        expect(second_row.get_by_role("checkbox")).not_to_be_checked()
        expect(third_row.get_by_role("checkbox")).to_be_checked()

    def test_shift_click_after_a_ctrl_click_untick_extends_rather_than_deselects(
        self, page: Page, app_server: str, big_mailbox: SeededMailbox,
    ) -> None:
        """A shift-click always selects the range it spans, never
        deselects it, whatever the anchor row's own ticked state happens
        to be -- Outlook and Gmail both treat shift-click as "extend the
        selection to here" unconditionally. Reproduces the shape that
        made this a product decision: tick a range, ctrl-click-untick one
        row in the middle (making it the anchor, unticked), then
        shift-click further along. Before this was fixed, that shift-click
        painted the whole range with the anchor's own (unticked) state,
        so ticking one row off *lost* five others; it must instead pick
        up every row the range spans, including the one just unticked."""
        message_ids = big_mailbox.message_ids
        rows = [mail_row(page, message_ids[-1 - i]) for i in range(7)]

        _open_big_mailbox(page, app_server, big_mailbox)
        expect(rows[0]).to_be_visible(timeout=15_000)
        page.get_by_role("switch", name="Group by conversation").click()

        # Tick rows 0..4 (5 selected): a checkbox click sets the anchor,
        # a shift-click on row 4's text extends the range to it.
        rows[0].hover()
        rows[0].get_by_role("checkbox").click()
        rows[4].click(modifiers=["Shift"])
        expect(page.get_by_text("5 selected", exact=True)).to_be_visible(timeout=10_000)

        # Ctrl-click-untick row 2: a plain checkbox click toggles that one
        # row and becomes the new (now-unticked) anchor.
        rows[2].get_by_role("checkbox").click()
        expect(page.get_by_text("4 selected", exact=True)).to_be_visible(timeout=10_000)

        # Shift-click row 6, extending from the unticked anchor at row 2.
        rows[6].click(modifiers=["Shift"])
        expect(page.get_by_text("7 selected", exact=True)).to_be_visible(timeout=10_000)
        for i in range(7):
            expect(rows[i].get_by_role("checkbox")).to_be_checked()

    def test_predicate_trash_confirm_names_the_action_it_performs(
        self, page: Page, app_server: str, big_mailbox: SeededMailbox,
    ) -> None:
        """A predicate's destructive-action confirm dialog names what it
        is actually about to do -- "Move to trash" -- rather than
        ConfirmDialog's own default "Delete permanently" leaking through,
        which it did for every action this dialog serves (move, spam,
        trash alike): a reversible move confirmed with a button that
        reads like an irreversible deletion. Cancelled rather than
        confirmed -- this mailbox is shared with other tests in this
        module."""
        message_ids = big_mailbox.message_ids
        top_row = mail_row(page, message_ids[-1])

        _open_big_mailbox(page, app_server, big_mailbox)
        expect(top_row).to_be_visible(timeout=15_000)
        page.get_by_role("switch", name="Group by conversation").click()

        top_row.hover()
        top_row.get_by_role("checkbox").click()
        page.get_by_role("button", name="Select", exact=True).click()
        page.get_by_role("menuitem", name="Every message in this folder", exact=True).click()
        # Not pinned to _MAILBOX_SIZE exactly: an earlier test in this
        # module may have inserted one more message into the same shared
        # mailbox.
        expect(page.get_by_text(re.compile(r"^\d+ selected$"))).to_be_visible(timeout=15_000)

        page.get_by_role("toolbar", name="Bulk actions").get_by_role(
            "button", name="Move to trash", exact=True,
        ).click()

        dialog = page.get_by_role("dialog")
        expect(dialog).to_be_visible(timeout=10_000)
        expect(dialog.get_by_text(re.compile(r"^Move to trash \d+ messages\?$"))).to_be_visible()
        expect(dialog.get_by_role("button", name="Delete permanently")).to_have_count(0)
        expect(dialog.get_by_role("button", name="Move to trash", exact=True)).to_be_visible()
        dialog.get_by_role("button", name="Cancel", exact=True).click()
        expect(dialog).to_have_count(0)

    def test_scrolling_does_not_grow_the_persisted_query_cache(
        self, page: Page, app_server: str, big_mailbox: SeededMailbox,
    ) -> None:
        """The mail list's own infinite query is excluded from
        persistence -- scrolling deep into it must never grow what's
        written to localStorage under the app's cache key."""

        _open_big_mailbox(page, app_server, big_mailbox)
        expect(page.locator('[data-testid="mail-row"]').first).to_be_visible(timeout=15_000)

        list_area = page.locator('[data-testid="mail-row"]').first
        list_area.hover()
        for _ in range(25):
            page.mouse.wheel(0, 4000)
        # The persister throttles writes to localStorage -- give the
        # trailing edge of that throttle a moment to fire before reading.
        page.wait_for_timeout(1500)

        cache_raw = page.evaluate(
            "() => window.localStorage.getItem('mail-verdict-query-cache')"
        )
        assert cache_raw is not None, "expected the query cache key to exist in localStorage"
        assert '"mails"' not in cache_raw, (
            "the mail list's infinite query was persisted -- it should be excluded"
        )

    def test_arriving_mail_issues_a_bounded_number_of_requests_when_scrolled_deep(
        self,
        page: Page,
        app_server: str,
        stack: Stack,
        big_mailbox: SeededMailbox,
    ) -> None:
        """A single new message must not turn a deeply-scrolled list into
        a refetch of every page it has ever loaded -- TanStack's infinite
        query refetches every already-fetched page on a non-directional
        invalidation, sequentially, with no cap. Scroll well past the
        bounded helper's page threshold, then insert one more message
        directly (the same postimap_events NOTIFY a real sync fires) and
        count requests to the list endpoint."""

        _open_big_mailbox(page, app_server, big_mailbox)
        expect(page.locator('[data-testid="mail-row"]').first).to_be_visible(timeout=15_000)

        list_area = page.locator('[data-testid="mail-row"]').first
        list_area.hover()
        for _ in range(40):
            page.mouse.wheel(0, 4000)
        # Let pagination settle -- fetchNextPage triggers a bit behind the
        # scroll itself, and the count below must not include this catch-up.
        page.wait_for_timeout(2000)

        list_requests: list[Request] = []
        page.on(
            "request",
            lambda req: list_requests.append(req) if "/messages" in req.url else None,
        )

        arrive(stack, big_mailbox, *many_mails(1))

        # Give the NOTIFY -> SSE -> client round trip a few seconds, then
        # a further quiet window to catch any delayed page refetches.
        page.wait_for_timeout(5000)

        assert len(list_requests) <= 3, (
            f"a single arriving message issued {len(list_requests)} requests to "
            f"the mail list endpoint on a deeply-scrolled folder: "
            f"{[r.url for r in list_requests]}"
        )

    def test_refocusing_the_window_does_not_replay_every_loaded_page(
        self, page: Page, app_server: str, big_mailbox: SeededMailbox,
    ) -> None:
        """TanStack's own refetch-on-window-focus replays an infinite
        query's every already-fetched page exactly the way a plain
        invalidate does -- unaffected by the bounded helper that guards
        the SSE path, and reachable by nothing more than alt-tabbing back
        to the browser. `visibilitychange` is what its focus manager
        actually listens for; the document need not really have been
        hidden for it to treat this as a refocus."""

        _open_big_mailbox(page, app_server, big_mailbox)
        expect(page.locator('[data-testid="mail-row"]').first).to_be_visible(timeout=15_000)

        list_area = page.locator('[data-testid="mail-row"]').first
        list_area.hover()
        for _ in range(40):
            page.mouse.wheel(0, 4000)
        page.wait_for_timeout(2000)

        list_requests: list[Request] = []
        page.on(
            "request",
            lambda req: list_requests.append(req) if "/messages" in req.url else None,
        )

        page.evaluate("() => window.dispatchEvent(new Event('visibilitychange'))")
        page.wait_for_timeout(3000)

        assert len(list_requests) <= 3, (
            f"refocusing the window issued {len(list_requests)} requests to the "
            f"mail list endpoint on a deeply-scrolled folder: "
            f"{[r.url for r in list_requests]}"
        )

    def test_bulk_action_over_the_whole_mailbox_stays_bounded(
        self, page: Page, app_server: str, big_mailbox: SeededMailbox,
    ) -> None:
        """PostIMAP's own trigger family fires one live-update event per
        row -- a bulk write over the whole mailbox emits `_MAILBOX_SIZE`
        of them in a burst far tighter than handling even one of them
        takes. Marks the whole predicate-selected mailbox read through
        the bulk panel (a single server-resolved statement, never an
        enumerated id list) and counts requests from the moment it fires
        through a quiet settling window -- unbounded per-event handling
        would turn this one click into roughly `_MAILBOX_SIZE` of them."""
        message_ids = big_mailbox.message_ids
        top_id = message_ids[-1]

        _open_big_mailbox(page, app_server, big_mailbox)
        top_row = mail_row(page, top_id)
        expect(top_row).to_be_visible(timeout=15_000)

        page.get_by_role("switch", name="Group by conversation").click()
        top_row.hover()
        top_row.get_by_role("checkbox").click()
        page.get_by_role("button", name="Select", exact=True).click()
        page.get_by_role("menuitem", name="Every message in this folder", exact=True).click()
        # Not pinned to _MAILBOX_SIZE exactly: an earlier test in this
        # module inserts one more message into the same shared mailbox.
        expect(page.get_by_text(re.compile(r"^\d+ selected$"))).to_be_visible(timeout=15_000)

        requests: list[Request] = []
        page.on(
            "request",
            lambda req: requests.append(req) if "/messages" in req.url or "/folders" in req.url
            else None,
        )

        page.get_by_role("toolbar", name="Bulk actions").get_by_role(
            "button", name="Mark as read", exact=True,
        ).click()

        # The write itself is the slow part (one statement over however
        # many rows match, server-side) -- wait for the bulk-action POST
        # to resolve, then a further quiet window for the event burst it
        # triggers to arrive and settle through the client's own
        # throttled flush before counting.
        expect(page.get_by_role("toolbar", name="Bulk actions")).to_have_count(
            0, timeout=30_000,
        )
        page.wait_for_timeout(4000)

        assert len(requests) <= 30, (
            f"marking the whole {_MAILBOX_SIZE}-message mailbox read issued "
            f"{len(requests)} requests -- expected a small, bounded number "
            f"regardless of how many rows the write actually touched: "
            f"{[r.url for r in requests]}"
        )

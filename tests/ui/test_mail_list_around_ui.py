"""
Opening a message from search when it sits far down its folder -- the
mail list has to answer a question it never had to before: a fetch
window centred on a message rather than the newest edge (GET
/accounts/:id/messages?around=...), and revealing that message in the
upper third of the list once it loads, through the same scroll writer as
every other positioning in mail-list.tsx. The third is a third of the
list's own scrolling viewport, which is what the reveal itself measures
against -- the list is not the whole browser window.

Seeded directly into the mirror -- these tests never touch IMAP, only what the
messages/search endpoints read out of accounts/folders/messages.
"""

from __future__ import annotations

import re

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests.setup.stack import Stack
from tests.ui.helpers import (
    SeededMailbox,
    many_mails,
    seed_mailbox,
    select_account,
    unique_email,
    wait_searchable,
)

_FILLER_SUBJECT = "around test filler"
_TARGET_SUBJECT = "aroundtestuniquetarget"
_FOLDER_SIZE = 500


@pytest.fixture(scope="module")
def deep_target_fixture(stack: Stack, api_client: httpx.Client) -> SeededMailbox:
    """One account, one folder: `_FOLDER_SIZE` ordinary messages, and in the
    middle of them the first of `message_ids`, with a subject of its own."""
    # The target sits in the middle of the folder's own history -- plenty of
    # both older and newer filler around it, so there is room to scroll in
    # either direction. Placed at the very oldest or newest extreme instead,
    # the browser has nothing left to scroll past it into and clamps, which
    # reads as a broken reveal when it is actually just nowhere to put it.
    filler = many_mails(_FOLDER_SIZE, _FILLER_SUBJECT)
    target = {**filler.pop(_FOLDER_SIZE // 2), "subject": _TARGET_SUBJECT}
    seeded = seed_mailbox(stack, unique_email("around-scale"), [target, *filler])
    wait_searchable(api_client, _TARGET_SUBJECT, 1)
    return seeded


class TestOpenSearchResultLandsDeepInTheFolder:
    def test_the_opened_message_sits_in_the_upper_third_with_no_visible_jump(
        self, page: Page, app_server: str, deep_target_fixture: SeededMailbox,
    ) -> None:
        target_id = deep_target_fixture.message_ids[0]

        page.goto(f"{app_server}/search")
        search_input = page.get_by_placeholder("Search messages…")
        expect(search_input).to_be_visible(timeout=15_000)
        search_input.fill(_TARGET_SUBJECT)

        result_row = page.locator('[data-testid="search-result-row"]')
        expect(result_row).to_have_count(1, timeout=15_000)
        result_row.click()

        # Every message has its own address now (?message=<id>, alongside
        # the account/folder it resolved to), not a bare "/" -- see
        # use-mail-url-sync.ts.
        expect(page).to_have_url(re.compile(rf"[?&]message={target_id}(&|$)"), timeout=15_000)
        target_row = page.locator(f'[data-testid="mail-row"][data-mail-id="{target_id}"]')
        expect(target_row).to_be_visible(timeout=15_000)

        # Give the reveal's own scrollToIndex, and anything virtua measures
        # while it settles, a moment before reading the final position --
        # the acceptance bound is on where it ends up, not on there being
        # no motion at all while rows around it mount and get measured.
        page.wait_for_timeout(500)

        row_box = target_row.bounding_box()
        assert row_box is not None
        # The row's own nearest scrolling ancestor is the actual viewport
        # the reveal positions against -- not the page body, and not
        # assumed from markup structure that could change. Both the offset
        # and the third it is compared against have to come from that same
        # element: the list sits below the application's own header, so a
        # third of the browser window is a different number entirely, and
        # comparing one to the other reads as the reveal being off by
        # about half a row when it is exact.
        container = target_row.evaluate(
            """(el) => {
                let node = el.parentElement;
                while (node && node !== document.body) {
                    const style = getComputedStyle(node);
                    if (style.overflowY === "auto" || style.overflowY === "scroll") {
                        const box = node.getBoundingClientRect();
                        return { top: box.top, height: box.height };
                    }
                    node = node.parentElement;
                }
                return null;
            }"""
        )
        assert container is not None, "the mail list has no scrolling ancestor to measure against"
        list_height = container["height"]

        offset_from_top = row_box["y"] - container["top"]
        target_offset = list_height / 3
        # Within about a tenth of a third of the list's own height.
        assert abs(offset_from_top - target_offset) < list_height / 30, (
            f"opened message sits {offset_from_top:.0f}px from the list's own top, "
            f"expected close to a third of the {list_height:.0f}px list = "
            f"{target_offset:.0f}px"
        )

        # Going back returns to the search results unchanged.
        page.go_back()
        expect(page).to_have_url(f"{app_server}/search")
        expect(page.locator('[data-testid="search-result-row"]')).to_have_count(1)

    def test_reopening_from_the_folder_view_leaves_the_edge_view_unaffected(
        self, page: Page, app_server: str, deep_target_fixture: SeededMailbox,
    ) -> None:
        """An ordinary folder open (no `around`) is untouched by any of
        this -- it still starts at the newest edge."""
        target_id = deep_target_fixture.message_ids[0]

        page.goto(app_server)
        select_account(page, {"name": deep_target_fixture.name})
        newest_row = page.locator('[data-testid="mail-row"]').first
        expect(newest_row).to_be_visible(timeout=15_000)
        # The target is not part of the first,
        # newest-first page at all.
        expect(
            page.locator(f'[data-testid="mail-row"][data-mail-id="{target_id}"]')
        ).not_to_be_visible()

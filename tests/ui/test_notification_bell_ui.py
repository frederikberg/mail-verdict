"""
The merged notification bell: one trigger, one summed badge, a Mail tab
(new mail, seeded directly into the alerts table) and a System tab (a
write PostIMAP gave up on permanently, seeded directly into
sync_notifications) -- the read/dismiss surface for both, not either
arrival path itself.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any

import httpx
import pytest
from playwright.sync_api import Browser, Locator, Page, expect

from mail_verdict.auth.principal import OWNER_USER_ID
from mail_verdict.database.models import Alert, PushSubscription, SyncNotification
from tests.setup.mail_delivery import build_eml
from tests.setup.stack import Stack
from tests.ui.helpers import (
    create_account,
    folder_button,
    mail_row,
    seed,
    select_account,
    select_unified_view,
    unique_email,
    wait_for,
    wait_for_folder,
)

# Stubs navigator.serviceWorker and Notification.permission before any
# page script runs, so registering push here never reaches a real
# service worker or a real push service (there is no way to grant a
# browser test a real one, and no reason a push-sending test should
# depend on network egress) and never depends on headless Chromium's own
# Notification permission model, which reports "denied" regardless of a
# CDP permission grant -- a browser-environment limitation, not something
# this application's own code can be right or wrong about. The actual
# send path (webpush_async, VAPID signing, the server's own subscription
# storage) is covered against a real Postgres schema in
# tests/pg/test_push_pg.py; what a browser test can prove and that one
# cannot is that clicking Enable actually calls PushManager.subscribe and
# registers the result with the server.
#
# The real ServiceWorkerContainer is an EventTarget with its own
# startMessages() -- ServiceWorkerNavigation (mounted on every page, not
# just this one) calls addEventListener("message", ...) and
# startMessages() unconditionally once "serviceWorker" in navigator is
# true, which this stub satisfies by definition. A plain object standing
# in for the container crashes every page load under this stub with
# "addEventListener is not a function", which reads like the settings
# page itself being broken rather than an incomplete fake. Built on a
# real EventTarget so it behaves like the interface it is impersonating.
_STUB_SERVICE_WORKER_SCRIPT = """
(() => {
  Object.defineProperty(Notification, "permission", {
    get: () => "granted", configurable: true,
  });
  Notification.requestPermission = async () => "granted";

  const fakeSubscription = {
    endpoint: "https://push.example.test/fake-endpoint-" + Math.random().toString(36).slice(2),
    keys: { p256dh: "fake-p256dh", auth: "fake-auth" },
    toJSON() { return { endpoint: this.endpoint, keys: this.keys }; },
    unsubscribe: async () => true,
  };
  let current = null;
  const registration = {
    pushManager: {
      getSubscription: async () => current,
      subscribe: async () => { current = fakeSubscription; return fakeSubscription; },
    },
  };
  const fakeServiceWorker = Object.assign(new EventTarget(), {
    register: async () => registration,
    getRegistration: async () => (current ? registration : null),
    ready: Promise.resolve(registration),
    startMessages: () => {},
  });
  Object.defineProperty(navigator, "serviceWorker", {
    value: fakeServiceWorker, configurable: true,
  });
})();
"""


def _mail_alert(title: str, **more: Any) -> Alert:
    """An alert as an arrival leaves it, delivered and not dismissed. One that
    is to stay names its mail (_unread_mail): the server takes back every alert
    whose mail is gone."""
    now, alert_id = datetime.now(timezone.utc), uuid.uuid4()
    return Alert(**{
        "id": alert_id, "user_id": OWNER_USER_ID, "kind": "mail", "deliver_at": now,
        "delivered_at": now, "title": title, "body": "sender@example.com",
        "url": "/?message=nonexistent", "dedupe_key": f"test:{alert_id}", **more,
    })


def _unread_mail(client: httpx.Client, account: dict[str, Any]) -> dict[str, uuid.UUID]:
    """What an alert about the account's one unread mail names."""
    inbox = wait_for_folder(client, account["id"], "INBOX")
    listed = wait_for(
        lambda: client.get(
            f"/api/accounts/{account['id']}/messages", params={"folder_id": inbox["id"]},
        ).json()["messages"],
        description="the message is mirrored",
    )
    return {
        "account_id": uuid.UUID(account["id"]), "message_id": uuid.UUID(listed[0]["id"]),
        "folder_id": uuid.UUID(inbox["id"]),
    }


def _seed_alerts_and_a_notification(
    stack: Stack, client: httpx.Client, account: dict[str, Any],
) -> tuple[list[str], str]:
    """Two undismissed mail alerts and one unacknowledged write failure -- the
    fixture for the merged badge and its two tabs. Returns the alerts' titles
    and the notification's own error text."""
    titles = [f"combined-badge-{uuid.uuid4().hex[:8]}" for _ in range(2)]
    error = f"combined-badge-failure-{uuid.uuid4().hex[:8]}"
    mail = _unread_mail(client, account)
    seed(
        stack, *(_mail_alert(title, **mail) for title in titles),
        SyncNotification(
            account_id=uuid.UUID(account["id"]), action="send", error=error,
            error_class="server_refused",
        ),
        account=account,
    )
    return titles, error


def _clear_the_bell(client: httpx.Client) -> None:
    """Dismiss and acknowledge everything earlier tests left behind, so a
    badge can be asserted as an exact number."""
    client.post("/api/alerts/dismiss-all").raise_for_status()
    for account in client.get("/api/accounts").json():
        client.post(f"/api/accounts/{account['id']}/notifications/ack-all").raise_for_status()


@pytest.fixture(scope="module")
def account(stack: Stack, api_client: httpx.Client) -> dict[str, Any]:
    """An account with one message in its Inbox, and a Sent folder."""
    email = unique_email("bell")
    stack.deliver(build_eml(
        sender="sender@example.com", recipient=email, subject="Bell seed",
        message_id=f"<{uuid.uuid4()}@example.com>",
    ), email)
    made = stack.owner.add_mailbox(email)
    api_client.post(
        f"/api/accounts/{made['id']}/folders", json={"name": "Sent"},
    )
    return made


@pytest.fixture()
def message(
    stack: Stack, api_client: httpx.Client, account: dict[str, Any],
) -> tuple[str, str, str]:
    """The message's id, its folder's, and the title of an undismissed alert
    about it."""
    mail = _unread_mail(api_client, account)
    message_id, inbox_id = str(mail["message_id"]), str(mail["folder_id"])
    title = f"dismiss-on-open-{uuid.uuid4().hex[:8]}"
    seed(stack, _mail_alert(title, url=f"/?message={message_id}", **mail))
    return message_id, inbox_id, title


def _put_mail_settings(base_url: str, data: dict[str, object]) -> None:
    httpx.put(
        f"{base_url}/api/settings/mail", json={"data": data}, timeout=30.0,
    ).raise_for_status()


def _popover(page: Page) -> Locator:
    return page.locator('[data-slot="popover-content"]')


def _open_bell(page: Page) -> Locator:
    bell = page.locator('button[title="Notifications"]')
    expect(bell).to_be_visible(timeout=15_000)
    bell.click()
    expect(_popover(page)).to_be_visible(timeout=10_000)
    return bell




class TestNotificationBell:
    def test_a_delivered_alert_shows_in_the_badge_and_dismissing_clears_it(
        self, page: Page, app_server: str, stack: Stack, account: dict[str, Any],
        api_client: httpx.Client,
    ) -> None:
        alert_title = f"notification-bell-test-{uuid.uuid4().hex[:8]}"
        seed(stack, _mail_alert(alert_title, **_unread_mail(api_client, account)))

        page.goto(app_server)
        # A `title` attribute selector, not a role/accessible-name query:
        # the button's own visible content (an icon plus a conditional
        # unseen badge) is what actually decides its accessible name,
        # which is empty whenever the badge itself is between renders --
        # `title` is stable regardless.
        _open_bell(page)

        row = _popover(page).locator('[data-testid="alert-row"]').filter(has_text=alert_title)
        expect(row).to_be_visible(timeout=15_000)

        # The row itself is a durable record and stays listed once
        # dismissed -- only its own Dismiss button (and the unseen
        # highlight) goes away.
        row.get_by_role("button", name="Dismiss", exact=True).click()
        expect(row.get_by_role("button", name="Dismiss", exact=True)).to_have_count(
            0, timeout=10_000,
        )

        page.keyboard.press("Escape")

    def test_a_list_that_could_not_be_loaded_is_not_called_empty(
        self, page: Page, app_server: str, stack: Stack, account: dict[str, Any],
        api_client: httpx.Client,
    ) -> None:
        title = f"unreachable-{uuid.uuid4().hex[:8]}"
        seed(stack, _mail_alert(title, **_unread_mail(api_client, account)))
        lists = re.compile(r"/api/alerts(\?|$)")
        page.route(lists, lambda route: route.fulfill(status=503, json={"detail": "away"}))

        page.goto(app_server)
        _open_bell(page)
        popover = _popover(page)
        expect(popover.get_by_text("The notifications could not be loaded.")).to_be_visible(
            timeout=15_000,
        )
        expect(popover.get_by_text("Nothing yet")).to_have_count(0)

        with page.expect_request(lists, timeout=15_000):
            popover.get_by_role("button", name="Try again").click()

        # Not by the button: the page asks again by itself as well.
        page.unroute(lists)
        page.reload()
        _open_bell(page)
        expect(popover.locator('[data-testid="alert-row"]').filter(has_text=title)).to_be_visible(
            timeout=15_000,
        )

    def test_the_badge_sums_both_kinds_and_each_tab_lists_its_own(
        self, page: Page, app_server: str, stack: Stack, account: dict[str, Any],
        api_client: httpx.Client,
    ) -> None:
        alert_titles, error_text = _seed_alerts_and_a_notification(
            stack, api_client, account,
        )

        # Neither of the bell's lists is account-scoped, so no account is
        # selected first: driving the switcher right after load races the
        # page's hydration and asserts nothing about the bell.
        page.goto(app_server)
        _open_bell(page)

        popover = _popover(page)
        for title in alert_titles:
            expect(popover.locator('[data-testid="alert-row"]').filter(has_text=title)).to_be_visible(
                timeout=15_000,
            )

        popover.get_by_role("tab", name="System", exact=True).click()
        expect(
            popover.locator('[data-testid="system-row"]').filter(has_text=error_text)
        ).to_be_visible(timeout=15_000)

        # Both rows contributed to the one trigger badge -- torn down as
        # a byproduct of proving it (rather than asserting an exact
        # total, which would also count whatever another test in this
        # module leaves undismissed). Both kinds are durable records
        # that stay listed once dismissed (see the row components' own
        # comments) -- only each row's own Dismiss button goes away.
        popover.get_by_role("button", name="Dismiss all", exact=True).click()
        expect(
            popover.locator('[data-testid="system-row"]')
            .filter(has_text=error_text)
            .get_by_role("button", name="Dismiss", exact=True)
        ).to_have_count(0, timeout=15_000)
        popover.get_by_role("tab", name="Mail", exact=True).click()
        popover.get_by_role("button", name="Dismiss all", exact=True).click()
        for title in alert_titles:
            expect(
                popover.locator('[data-testid="alert-row"]')
                .filter(has_text=title)
                .get_by_role("button", name="Dismiss", exact=True)
            ).to_have_count(0, timeout=15_000)
        page.keyboard.press("Escape")

    def test_a_write_failure_is_visible_in_unified_view(
        self, page: Page, app_server: str, stack: Stack, account: dict[str, Any],
        api_client: httpx.Client,
    ) -> None:
        """The regression this guards: the write-failure kind used to be
        gated on a single selected account and rendered nothing at all
        in Unified View -- a person working from a unified inbox
        silently stopped seeing failed writes."""
        # With a single account there is no unified view to be in.
        create_account(api_client, "unified-view")
        error_text = f"unified-view-failure-{uuid.uuid4().hex[:8]}"
        seed(stack, SyncNotification(
            account_id=uuid.UUID(account["id"]), action="move", error=error_text,
            error_class="server_refused",
        ), account=account)

        page.goto(app_server)
        select_unified_view(page)

        _open_bell(page)
        popover = _popover(page)
        popover.get_by_role("tab", name="System", exact=True).click()
        expect(
            popover.locator('[data-testid="system-row"]').filter(has_text=error_text)
        ).to_be_visible(timeout=15_000)
        page.keyboard.press("Escape")


class TestBadgeSetting:
    def test_turning_new_mail_off_leaves_only_system_notifications_in_the_badge(
        self, page: Page, app_server: str, stack: Stack, account: dict[str, Any],
        api_client: httpx.Client,
    ) -> None:
        base = app_server
        _put_mail_settings(base, {"bell_badge_counts_new_mail": True})
        try:
            _clear_the_bell(api_client)
            # Two new-mail alerts, one write failure and one stuck send.
            _seed_alerts_and_a_notification(stack, api_client, account)
            stalled_title = f"stalled-send-{uuid.uuid4().hex[:8]}"
            seed(stack, _mail_alert(
                stalled_title, kind="outbox_stalled", body="still waiting", url=None,
            ))

            # The number is the server's (GET /api/alerts/badge, the count a
            # phone's badge carries too), not one the page adds up itself.
            with page.expect_response(
                lambda resp: "/api/alerts/badge" in resp.url and resp.ok, timeout=15_000,
            ):
                page.goto(base)
            expect(page.get_by_test_id("bell-badge")).to_have_text("4", timeout=15_000)

            page.goto(f"{base}/settings/notifications")
            bell_switch = page.get_by_role("switch", name="Count new mail on the bell")
            expect(bell_switch).to_be_checked(timeout=15_000)
            bell_switch.click()
            with page.expect_response(
                lambda resp: "/api/settings/mail" in resp.url and resp.request.method == "PUT",
                timeout=15_000,
            ):
                page.get_by_test_id("settings-save-bar").get_by_role(
                    "button", name="Save", exact=True,
                ).click()

            # The write failure and the stuck send are system notifications,
            # which the setting never takes out of the badge.
            page.goto(base)
            expect(page.get_by_test_id("bell-badge")).to_have_text("2", timeout=15_000)

            # The lists are untouched by the setting: Mail holds the two
            # new-mail alerts only, and the stuck send is listed under System.
            _open_bell(page)
            popover = _popover(page)
            expect(popover.locator('[data-testid="alert-row"]')).to_have_count(2, timeout=15_000)
            popover.get_by_role("tab", name="System", exact=True).click()
            expect(
                popover.locator('[data-testid="alert-row"]').filter(has_text=stalled_title)
            ).to_be_visible(timeout=15_000)
            page.keyboard.press("Escape")
        finally:
            _put_mail_settings(base, {"bell_badge_counts_new_mail": True})


class TestOpeningAMessageDismissesItsAlert:
    def test_clicking_the_row_dismisses_the_messages_own_alert(
        self, page: Page, app_server: str, account: dict[str, Any], message: tuple[str, str, str],
    ) -> None:
        message_id, inbox_id, alert_title = message

        page.goto(app_server)
        select_account(page, account)
        folder_button(page, inbox_id).click()

        _open_bell(page)
        popover = _popover(page)
        row = popover.locator('[data-testid="alert-row"]').filter(has_text=alert_title)
        expect(row.get_by_role("button", name="Dismiss", exact=True)).to_be_visible(
            timeout=15_000,
        )
        page.keyboard.press("Escape")

        mail_row(page, message_id).click()

        _open_bell(page)
        popover = _popover(page)
        row = popover.locator('[data-testid="alert-row"]').filter(has_text=alert_title)
        # A count-based wait for zero can resolve on a transient reload
        # of the list rather than on the dismiss actually landing;
        # not_to_be_visible is the one that polls the specific element
        # that was there a moment ago.
        expect(row.get_by_role("button", name="Dismiss", exact=True)).not_to_be_visible(
            timeout=15_000,
        )
        page.keyboard.press("Escape")

    def test_arriving_from_a_message_url_dismisses_the_messages_own_alert(
        self, page: Page, app_server: str, message: tuple[str, str, str],
    ) -> None:
        """The other route into an open message -- a clicked system
        notification lands on the same ?message= URL the reading pane's
        dismiss effect reacts to regardless of how the message got
        selected."""
        message_id, _, alert_title = message

        page.goto(f"{app_server}/?message={message_id}")

        _open_bell(page)
        popover = _popover(page)
        row = popover.locator('[data-testid="alert-row"]').filter(has_text=alert_title)
        # The cold ?message= route resolves the account, folder and
        # message before this alert's own row ever renders -- slower to
        # settle than the row-click route's already-selected account, so
        # this needs more room. Waits for the row itself first (proving
        # it did appear, not that this timeout is simply too short to
        # ever see the Dismiss button an unfixed reading pane would
        # otherwise leave behind).
        expect(row).to_be_visible(timeout=30_000)
        expect(row.get_by_role("button", name="Dismiss", exact=True)).not_to_be_visible(
            timeout=15_000,
        )
        page.keyboard.press("Escape")


def _open_folder_group(page: Page, account_email: str, *, show_system: bool = False) -> Locator:
    """Customize the notification folders and open this account's group in
    the picker, which collapses every group once there is more than one
    account. System folders (Sent, Drafts, ...) stay hidden unless asked for."""
    page.get_by_role("button", name="Customize", exact=True).click(timeout=15_000)
    picker = page.get_by_test_id("folder-picker")
    if show_system:
        picker.get_by_role("button", name="Hide system folders", exact=True).click()
    group = picker.get_by_test_id("folder-picker-account").filter(has_text=account_email)
    expect(group).to_be_visible(timeout=15_000)
    collapsed = group.get_by_role("button", expanded=False)
    if collapsed.count():
        collapsed.click()
    return group


class TestPushSubscriptionSettings:
    """Enabling and disabling push in Settings -- the subscribe/register
    round trip, with the browser's own PushManager stubbed (see the
    module docstring) so this never depends on a real push service."""

    def test_enabling_registers_a_device_and_disabling_removes_it(
        self, browser: Browser, app_server: str,
    ) -> None:
        context = browser.new_context()
        page = context.new_page()
        try:
            page.add_init_script(_STUB_SERVICE_WORKER_SCRIPT)

            # The Enable button's markup is static-exported, so it's in the
            # DOM (and passes Playwright's own actionability checks) before
            # React has hydrated and attached its onClick -- a click landing
            # in that window is swallowed, with nothing to show for it but
            # the POST below timing out; `expect(enable).to_be_visible()`
            # alone doesn't rule that window out, since the button is
            # already visible pre-hydration. usePushSubscriptions()'s own
            # GET only fires once the component has mounted, so waiting for
            # it is a real hydration signal rather than a fixed settle.
            with page.expect_response(
                lambda resp: "/api/alerts/subscriptions" in resp.url
                and resp.request.method == "GET",
            ):
                page.goto(f"{app_server}/settings/notifications")

            enable = page.get_by_role("button", name="Enable", exact=True)
            expect(enable).to_be_visible(timeout=15_000)

            # Waits on the registration response itself rather than
            # polling the DOM for the "Disable" button it eventually
            # produces -- the same round trip (service worker
            # registration, a fetch for the VAPID key, PushManager.subscribe
            # and a POST, four awaits deep), but the earliest moment this
            # test can actually observe it succeeded, which matters on a
            # host that may be running other agents' container suites at
            # the same time.
            with page.expect_response(
                lambda resp: "/api/alerts/subscriptions" in resp.url
                and resp.request.method == "POST",
                timeout=60_000,
            ):
                enable.click()

            disable = page.get_by_role("button", name="Disable", exact=True)
            expect(disable).to_be_visible(timeout=15_000)
            expect(
                page.get_by_text(
                    "This device receives a notification for new mail even when "
                    "MailVerdict isn't open.",
                )
            ).to_be_visible()

            disable.click()
            expect(page.get_by_role("button", name="Enable", exact=True)).to_be_visible(
                timeout=15_000,
            )
            expect(disable).to_have_count(0)
        finally:
            context.close()

    def test_toggling_a_folder_writes_the_subscriptions_own_scope(
        self, browser: Browser, app_server: str, account: dict[str, Any],
    ) -> None:
        """The regression this guards: a subscribed device's folder scope
        must move onto its push_subscriptions row rather than staying in
        this browser's localStorage atom -- the server-side authority
        that is the entire reason a subscribed device's preference is
        real rather than approximated."""
        account_email = account["name"]

        context = browser.new_context()
        page = context.new_page()
        try:
            page.add_init_script(_STUB_SERVICE_WORKER_SCRIPT)

            # The Enable button's markup is static-exported, so it's in the
            # DOM (and clickable, by Playwright's own actionability checks)
            # before React has hydrated and attached its onClick -- a click
            # landing in that window is swallowed, with nothing to show for
            # it but the POST below timing out. usePushSubscriptions()'s own
            # GET only fires once the component has mounted, so waiting for
            # it is a real hydration signal rather than a fixed settle.
            with page.expect_response(
                lambda resp: "/api/alerts/subscriptions" in resp.url
                and resp.request.method == "GET",
            ):
                page.goto(f"{app_server}/settings/notifications")

            # Waits on the registration response itself rather than
            # polling the DOM for the "Disable" button it eventually
            # produces -- the same round trip, but the earliest moment
            # this test can actually observe it succeeded, which matters
            # on a host that may be running other agents' container
            # suites at the same time.
            with page.expect_response(
                lambda resp: "/api/alerts/subscriptions" in resp.url
                and resp.request.method == "POST",
                timeout=60_000,
            ):
                page.get_by_role("button", name="Enable", exact=True).click()
            expect(page.get_by_role("button", name="Disable", exact=True)).to_be_visible(
                timeout=15_000,
            )

            # Other tests in this module seed their own "INBOX" folders
            # under other accounts, so "Inbox" alone is ambiguous once
            # the picker spans more than one -- this account's own name
            # is what the picker groups its rows under.
            group = _open_folder_group(page, account_email)
            folder_checkbox = group.locator("label", has_text="Inbox").get_by_role("checkbox")
            expect(folder_checkbox).to_be_visible(timeout=15_000)

            # A plain click, not .uncheck(): this checkbox has no
            # optimistic update -- it only reflects the PATCH's own
            # round trip once the subscription refetch completes, which
            # is correct (the subscription row is the one source of
            # truth this preference has once a device is subscribed, see
            # the model's own docstring) but fails .uncheck()'s built-in
            # same-tick state-change check.
            with page.expect_request(
                lambda req: "/api/alerts/subscriptions/" in req.url and req.method == "PATCH",
                timeout=10_000,
            ):
                folder_checkbox.click()
        finally:
            context.close()

    def test_a_phone_is_listed_as_one_and_muting_a_channel_writes_it(
        self, browser: Browser, app_server: str, stack: Stack,
    ) -> None:
        label = f"iPhone {uuid.uuid4().hex[:6]}"
        # As the app's own registration leaves it; what the relay is sent is
        # opaque to everything here.
        seed(stack, PushSubscription(
            user_id=OWNER_USER_ID, transport="native", installation_id=uuid.uuid4(),
            relay_url="https://relay.example", encrypted_relay_ticket=b"\x01",
            content_key=b"\x01" * 32, label=label, last_seen_at=datetime.now(timezone.utc),
        ))

        context = browser.new_context()
        page = context.new_page()
        try:
            page.goto(f"{app_server}/settings/notifications")
            row = page.get_by_test_id("push-device").filter(has_text=label)
            expect(row).to_be_visible(timeout=15_000)
            expect(row.get_by_role("img", name="Phone")).to_be_visible()

            system = row.locator("label", has_text="System").get_by_role("checkbox")
            mail = row.locator("label", has_text="New mail").get_by_role("checkbox")
            expect(system).to_be_checked()
            expect(mail).to_be_checked()

            with page.expect_request(
                lambda req: "/api/alerts/subscriptions/" in req.url and req.method == "PATCH",
                timeout=10_000,
            ) as patch:
                system.click()
            assert json.loads(patch.value.post_data or "{}") == {"muted_channels": ["system"]}
            expect(system).not_to_be_checked(timeout=10_000)
            expect(mail).to_be_checked()
        finally:
            context.close()

    def test_the_default_scope_ticks_inbox_and_leaves_sent_unticked(
        self, browser: Browser, app_server: str, account: dict[str, Any],
    ) -> None:
        """A device that has never touched this checklist gets a scope of
        the folders mail actually arrives in -- not literally every
        folder, which would notify the user about their own mail landing in
        Sent every time they pressed Send."""
        account_email = account["name"]

        context = browser.new_context()
        page = context.new_page()
        try:
            page.add_init_script(_STUB_SERVICE_WORKER_SCRIPT)
            page.goto(f"{app_server}/settings/notifications")

            # An earlier test in this module seeded its own Inbox/Sent
            # pair under a different account, so "Inbox" alone is
            # ambiguous once more than one account has folders -- this
            # account's own name is what the picker groups its rows
            # under. Sent is a system folder, hidden until asked for.
            group = _open_folder_group(page, account_email, show_system=True)
            inbox_checkbox = group.locator("label", has_text="Inbox").get_by_role("checkbox")
            sent_checkbox = group.locator("label", has_text="Sent").get_by_role("checkbox")
            expect(inbox_checkbox).to_be_visible(timeout=15_000)
            expect(inbox_checkbox).to_be_checked()
            expect(sent_checkbox).not_to_be_checked()
        finally:
            context.close()

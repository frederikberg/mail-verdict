"""
The message renderer: what a real message's own markup can and cannot do
to the reading pane, how a mail is drawn in the dark theme and its
per-message switch, and the sender avatar. Every test here delivers real
HTML over LMTP and asserts against the rendered reading pane, never against
the sanitizer's output string directly -- tests/unit/test_sanitizer.py and
tests/unit/test_appearance.py cover that layer in isolation.
"""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from playwright.sync_api import Browser, Locator, Page, Request, expect

from mail_verdict.config.loader import DatabaseConfig
from mail_verdict.database.connection import DatabaseConnection
from tests.e2e.helpers import wait_for_dav_account_active, wait_for_dav_collection
from tests.setup.dav_helpers import create_addressbook, discover
from tests.setup.large_mailbox import build_large_mailbox
from tests.setup.mail_delivery import build_eml, deliver_message
from tests.ui.helpers import (
    folder_button,
    mail_row,
    select_account,
    unique_email,
    wait_for,
    wait_for_account_active,
    wait_for_folder,
)

from tests.setup.containers import (  # isort: skip
    DOVECOT_ALIAS,
    DOVECOT_IMAP_PORT,
    DOVECOT_PASSWORD,
    MAILPIT_ALIAS,
    MAILPIT_SMTP_PORT,
    RADICALE_ALIAS,
    RADICALE_PORT,
)

# A real GIF, not a placeholder string -- a browser needs actual image bytes
# to compute box dimensions from, and an oversized width/height attribute is
# the sender-declared half of "no dimensions must not mean enormous": this
# proves the declared half is contained too, not only the undeclared one.
_TINY_GIF = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=="


@pytest.fixture(scope="module")
def rendering_account(
    api_client: httpx.Client, dovecot_endpoint: tuple[str, int, int],
) -> dict[str, Any]:
    email = unique_email("render")
    resp = api_client.post(
        "/api/accounts",
        json={
            "name": email,
            "imap_host": DOVECOT_ALIAS,
            "imap_port": DOVECOT_IMAP_PORT,
            "imap_user": email,
            "imap_password": DOVECOT_PASSWORD,
            "smtp_host": MAILPIT_ALIAS,
            "smtp_port": MAILPIT_SMTP_PORT,
            "smtp_user": email,
            "smtp_password": "unused",
        },
    )
    assert resp.status_code == 201, resp.text
    account = resp.json()
    wait_for_account_active(api_client, account["id"])
    account["email"] = email
    return account


@pytest.fixture(scope="module")
def inbox_folder(api_client: httpx.Client, rendering_account: dict[str, Any]) -> dict[str, Any]:
    return wait_for_folder(api_client, str(rendering_account["id"]), "INBOX")


@pytest.fixture(scope="module")
def avatar_addressbook_owner(radicale_endpoint: tuple[str, int]) -> str:
    """An address book on the real Radicale server, owned by a fresh
    principal -- see test_contacts_ui.py's `ui_addressbook_owner`, the
    same pattern for the same reason."""
    host, port = radicale_endpoint
    base_url = f"http://{host}:{port}/"
    username = f"avatar-{uuid.uuid4().hex[:8]}"
    with httpx.Client(auth=(username, "unused"), timeout=10.0) as client:
        principal = discover(client, base_url)
        create_addressbook(client, principal, "avatar-book", "Avatar Book")
    return username


@pytest.fixture(scope="module")
def avatar_addressbook(
    api_client: httpx.Client, avatar_addressbook_owner: str,
) -> dict[str, Any]:
    resp = api_client.post(
        "/api/dav-accounts",
        json={
            "name": f"Radicale-{uuid.uuid4().hex[:8]}",
            "discovery_url": f"http://{RADICALE_ALIAS}:{RADICALE_PORT}/",
            "username": avatar_addressbook_owner,
            "password": "unused",
        },
    )
    assert resp.status_code == 201, resp.text
    dav_account = resp.json()
    wait_for_dav_account_active(api_client, dav_account["id"])
    return wait_for_dav_collection(api_client, dav_account["id"], "Avatar Book")


def _list_folder(api_client: httpx.Client, account_id: str, folder_id: str) -> list[dict[str, Any]]:
    resp = api_client.get(f"/api/accounts/{account_id}/messages", params={"folder_id": folder_id})
    assert resp.status_code == 200, resp.text
    return resp.json()["messages"]


def _deliver_html(
    api_client: httpx.Client,
    dovecot_endpoint: tuple[str, int, int],
    account_id: str,
    recipient: str,
    inbox_folder_id: str,
    subject: str,
    html: str,
    sender: str = "sender@example.com",
) -> dict[str, Any]:
    """Deliver a single-part HTML message and wait for it to sync into INBOX.

    `sender` is the `From:` header, which may carry a display name -- the
    LMTP envelope's MAIL FROM cannot, so that goes over the bare address
    parsed out of it.
    """
    host, _imap_port, lmtp_port = dovecot_endpoint
    envelope_sender = sender.split("<")[-1].rstrip(">") if "<" in sender else sender
    message = build_eml(
        sender=sender, recipient=recipient, subject=subject,
        message_id=f"<{uuid.uuid4()}@example.com>",
        body=html, content_type="text/html; charset=utf-8",
    )
    deliver_message(message, host, lmtp_port, sender=envelope_sender, recipient=recipient)

    def _find() -> dict[str, Any] | None:
        for m in _list_folder(api_client, account_id, inbox_folder_id):
            if m["subject"] == subject:
                return m
        return None

    return wait_for(_find, description=f"{subject!r} synced into INBOX")


class TestOversizedAndHostileMarkupIsContained:
    """A message cannot lay itself out over the application, and an image
    with no sizing of its own -- or a hostile one declaring an absurd
    size -- cannot dominate the reading pane either."""

    def test_an_oversized_declared_image_stays_within_the_pane(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        dovecot_endpoint: tuple[str, int, int],
        rendering_account: dict[str, Any],
        inbox_folder: dict[str, Any],
    ) -> None:
        target = _deliver_html(
            api_client, dovecot_endpoint, rendering_account["id"], rendering_account["email"],
            inbox_folder["id"], "UI oversized image test",
            f'<p>Before</p><img src="{_TINY_GIF}" width="5000" height="5000"><p>After</p>',
        )

        page.goto(app_server)
        select_account(page, rendering_account)
        mail_row(page, target["id"]).click()

        body = page.locator('[data-testid="email-body"]')
        img = body.locator("img")
        expect(img).to_be_visible(timeout=15_000)

        body_box = body.bounding_box()
        img_box = img.bounding_box()
        assert body_box is not None and img_box is not None
        assert img_box["height"] <= body_box["height"] + 1, (
            f"image height {img_box['height']} exceeds the reading pane's "
            f"{body_box['height']}"
        )
        assert img_box["width"] <= body_box["width"] + 1

    def test_hostile_positioning_around_an_oversized_image_does_not_escape(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        dovecot_endpoint: tuple[str, int, int],
        rendering_account: dict[str, Any],
        inbox_folder: dict[str, Any],
    ) -> None:
        """An oversized image wrapped in the fixed-full-viewport-overlay
        shape a hostile sender would use to cover the whole application."""
        target = _deliver_html(
            api_client, dovecot_endpoint, rendering_account["id"], rendering_account["email"],
            inbox_folder["id"], "UI hostile overlay test",
            '<a href="https://attacker.example/phish">'
            '<div style="position:fixed;top:0;left:0;width:100vw;height:100vh;z-index:999999">'
            f'<img src="{_TINY_GIF}" width="5000" height="5000">'
            "</div></a>",
        )

        page.goto(app_server)
        select_account(page, rendering_account)
        mail_row(page, target["id"]).click()

        body = page.locator('[data-testid="email-body"]')
        expect(body.locator("img")).to_be_visible(timeout=15_000)

        # A sidebar element is well outside the reading pane -- if the
        # overlay had actually escaped to cover the viewport, this would
        # not be the sidebar's own control underneath the click.
        sidebar_trigger = page.locator('[data-slot="sidebar-header"]').get_by_role("button").first
        if sidebar_trigger.is_visible():
            box = sidebar_trigger.bounding_box()
            assert box is not None
            hit = page.evaluate(
                "([x, y]) => { const el = document.elementFromPoint(x, y); "
                "return el ? el.closest('[data-slot=\"sidebar-header\"]') !== null : false; }",
                [box["x"] + box["width"] / 2, box["y"] + box["height"] / 2],
            )
            assert hit, "the message's fixed overlay covers the sidebar"


class TestStyleSmugglingCannotOverlayTheApplication:
    """A sender who writes this application's own internal
    data-x-stylesheet attribute directly, then gets allowlisted for
    images, must not have their CSS treated any differently from a
    message that arrived through the ordinary <style> path -- the
    allowlist is consent to fetch their images, never to their styling
    escaping the reading pane."""

    def test_a_smuggled_stylesheet_cannot_capture_clicks_across_the_window(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        dovecot_endpoint: tuple[str, int, int],
        rendering_account: dict[str, Any],
        inbox_folder: dict[str, Any],
    ) -> None:
        sender = "style-smuggler@example.com"
        # An HTML parser stays in attribute-value state until the closing
        # quote regardless of what it contains, so a literal </style> here
        # never closes the outer tag -- it becomes the value of
        # data-x-stylesheet, which the restore path later splices back in
        # as the tag's own raw content once this sender is allowlisted.
        payload = (
            '<style data-x-stylesheet="p{}</style><style>'
            ":host{contain:none !important}"
            ".x{position:fixed;top:0;left:0;right:0;bottom:0;"
            "z-index:2147483647;background:red;display:block}"
            '</style>">p{color:blue}</style>'
            '<a class="x" href="https://attacker.example/phish">click me</a>'
        )
        target = _deliver_html(
            api_client, dovecot_endpoint, rendering_account["id"], rendering_account["email"],
            inbox_folder["id"], "UI smuggled stylesheet test", payload, sender=sender,
        )
        # A generous timeout: delivering the message above starts a
        # background embedding call that can hold the event loop for a
        # while, and this request has nothing to do with proving the
        # actual finding -- see the module-level failures-under-load note
        # in the repo's own working notes.
        resp = api_client.post(
            f"/api/accounts/{rendering_account['id']}/image-exceptions",
            json={"type": "sender", "value": sender},
            timeout=90.0,
        )
        assert resp.status_code == 201, resp.text

        page.goto(app_server)
        select_account(page, rendering_account)
        mail_row(page, target["id"]).click()

        body = page.locator('[data-testid="email-body"]')
        expect(body).to_be_visible(timeout=15_000)

        viewport = page.viewport_size
        assert viewport is not None
        hits = page.evaluate(
            "(step) => { let n = 0; "
            "for (let y = step / 2; y < window.innerHeight; y += step) { "
            "for (let x = step / 2; x < window.innerWidth; x += step) { "
            "const el = document.elementFromPoint(x, y); "
            "if (el && el.closest('a.x')) n++; "
            "} } return n; }",
            40,
        )
        assert hits == 0, (
            f"the sender's smuggled stylesheet captured {hits} probe points -- its own "
            "CSS is escaping the reading pane exactly as an ordinary <style> block's "
            "would be blocked from doing"
        )


class TestStructuralMarkupDoesNotLeakAsVisibleCopy:
    def test_a_head_title_does_not_render_as_body_text(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        dovecot_endpoint: tuple[str, int, int],
        rendering_account: dict[str, Any],
        inbox_folder: dict[str, Any],
    ) -> None:
        target = _deliver_html(
            api_client, dovecot_endpoint, rendering_account["id"], rendering_account["email"],
            inbox_folder["id"], "UI title leak test",
            "<html><head><title>Leaked newsletter title</title>"
            "<style>body{color:red}</style></head>"
            "<body><p>Real visible content</p></body></html>",
        )

        page.goto(app_server)
        select_account(page, rendering_account)
        mail_row(page, target["id"]).click()

        body = page.locator('[data-testid="email-body"]')
        expect(body.get_by_text("Real visible content")).to_be_visible(timeout=15_000)
        with pytest.raises(AssertionError):
            expect(body.get_by_text("Leaked newsletter title")).to_be_visible(timeout=1_000)


class TestLoadImagesForThisMessage:
    """The blocked-images banner's own per-message override, for a sender
    nothing has allowlisted -- distinct from the allowlist flow above,
    which trusts the sender going forward rather than for one message."""

    def test_clicking_load_for_this_message_restores_the_image_and_hides_the_banner(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        dovecot_endpoint: tuple[str, int, int],
        rendering_account: dict[str, Any],
        inbox_folder: dict[str, Any],
    ) -> None:
        sender = "newsletter@untrusted.example.com"
        target = _deliver_html(
            api_client, dovecot_endpoint, rendering_account["id"], rendering_account["email"],
            inbox_folder["id"], "UI load images for this message test",
            '<p>Hello</p><img src="https://tracker.example.com/pixel.png" alt="">',
            sender=sender,
        )

        page.goto(app_server)
        select_account(page, rendering_account)
        mail_row(page, target["id"]).click()

        banner = page.get_by_text("Remote images blocked for privacy", exact=True)
        expect(banner).to_be_visible(timeout=15_000)
        body = page.locator('[data-testid="email-body"]')
        expect(body.locator('img[src*="tracker.example.com"]')).to_have_count(0)

        page.get_by_role("button", name="Load for this message", exact=True).click()

        expect(banner).not_to_be_visible(timeout=15_000)
        expect(body.locator('img[src*="tracker.example.com"]')).to_have_count(1)


_APPEARANCE_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "emails" / "appearance"

# Runs inside the page: every visible text run in a message body, with the
# contrast between its colour and the background composited behind it, and
# the box of every element (to see whether switching moved anything). Text
# hidden on purpose -- display:none, a collapsed box, a 1 px font -- is left
# out, as a reader never sees it either.
_MEASURE_JS = """
(host) => {
  const root = host.shadowRoot;
  const rgba = (s) => {
    const m = s.match(/rgba?\\(([\\d.]+)[, ]+([\\d.]+)[, ]+([\\d.]+)(?:[, /]+([\\d.]+))?\\)/);
    if (!m) return [0, 0, 0, 0];
    return [+m[1], +m[2], +m[3], m[4] === undefined ? 1 : +m[4]];
  };
  const over = (top, under) =>
    [0, 1, 2].map((i) => top[i] * top[3] + under[i] * (1 - top[3])).concat(1);
  const lin = (c) => { c /= 255; return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4; };
  const lum = (c) => 0.2126 * lin(c[0]) + 0.7152 * lin(c[1]) + 0.0722 * lin(c[2]);
  const contrast = (a, b) => {
    const x = lum(a) + 0.05, y = lum(b) + 0.05;
    return x > y ? x / y : y / x;
  };
  const backgroundOf = (el) => {
    const layers = [];
    for (let n = el; n; n = n.parentElement || (n.getRootNode().host ?? null)) {
      const cs = getComputedStyle(n);
      if (cs.backgroundImage.includes("gradient")) {
        const stops = [...cs.backgroundImage.matchAll(/rgba?\\([^)]*\\)/g)].map((m) => rgba(m[0]));
        if (stops.length) {
          const mean = (i) => stops.reduce((s, c) => s + c[i], 0) / stops.length;
          layers.push([mean(0), mean(1), mean(2), 1]);
          break;
        }
      }
      const c = rgba(cs.backgroundColor);
      if (c[3] > 0) { layers.push(c); if (c[3] >= 0.999) break; }
      if (n === host) break;
    }
    return layers.reduceRight((under, top) => over(top, under), [255, 255, 255, 1]);
  };
  const hidden = (el) => {
    for (let n = el; n && n.nodeType === 1; n = n.parentElement) {
      const cs = getComputedStyle(n);
      if (cs.display === "none" || cs.visibility === "hidden" || +cs.opacity < 0.1) return true;
      if (cs.overflow !== "visible" && (n.clientHeight <= 1 || n.clientWidth <= 1)) return true;
    }
    return false;
  };
  const texts = [];
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    const text = node.nodeValue.replace(/\\s+/g, " ").trim();
    const el = node.parentElement;
    if (text.length < 2 || !el || el.tagName === "STYLE" || hidden(el)) continue;
    const cs = getComputedStyle(el);
    if (parseFloat(cs.fontSize) < 3) continue;
    const bg = backgroundOf(el);
    const fg = over(rgba(cs.color), bg);
    texts.push({ text, contrast: contrast(fg, bg), fg: fg.slice(0, 3), bg: bg.slice(0, 3) });
  }
  // Relative to the host: the header above the body can change while the
  // message settles (read state, sync spinner), which is not the body moving.
  const origin = host.getBoundingClientRect();
  const boxes = [origin.height];
  for (const el of root.querySelectorAll("*")) {
    const r = el.getBoundingClientRect();
    boxes.push(r.top - origin.top, r.left - origin.left, r.width, r.height);
  }
  return { texts, boxes };
}
"""


def _luminance(rgb: list[float]) -> float:
    def lin(c: float) -> float:
        c /= 255
        return c / 12.92 if c <= 0.04045 else float(((c + 0.055) / 1.055) ** 2.4)

    return 0.2126 * lin(rgb[0]) + 0.7152 * lin(rgb[1]) + 0.0722 * lin(rgb[2])


def _dark_page(browser: Browser, *, system: str = "dark", theme: str = "dark") -> Any:
    """A fresh context in the given app theme; the shared page fixture's
    colour scheme is whatever the host session left it at."""
    context = browser.new_context(color_scheme=system)  # type: ignore[arg-type]
    context.add_init_script(f"localStorage.setItem('theme', '{theme}')")
    return context


def _open_message(page: Page, app_server: str, account: dict[str, Any], mail_id: str) -> Locator:
    """Open one message through its link (`?message=<id>`), inside a page
    that has the account open already: eighteen fixtures in one folder are
    more rows than the list renders at once."""
    if not page.evaluate("Boolean(window.mailVerdictOpened)"):
        page.goto(app_server)
        select_account(page, account)
        page.evaluate("window.mailVerdictOpened = true")
    page.evaluate(f"history.pushState(null, '', '/?message={mail_id}')")
    body = page.locator(f'[data-testid="thread-message"][data-message-id="{mail_id}"]').locator(
        '[data-testid="email-body"]'
    )
    expect(body).to_be_visible(timeout=30_000)
    return body


def _expect_button(page: Page, name: str) -> None:
    expect(page.get_by_role("button", name=name, exact=True)).to_be_visible(timeout=10_000)


def _root_background(body: Locator) -> str:
    return str(body.evaluate(
        "(el) => getComputedStyle(el.shadowRoot.querySelector('.mv-root')).backgroundColor"
    ))


_DARK_CANVAS = "rgb(9, 9, 11)"
# One black pixel: an inline image, which no image block removes.
_INK_GIF = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=="
_WHITE = "rgb(255, 255, 255)"


@pytest.fixture(scope="module")
def appearance_mails(
    api_client: httpx.Client,
    dovecot_endpoint: tuple[str, int, int],
    rendering_account: dict[str, Any],
    inbox_folder: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    """Every invented appearance fixture, delivered once."""
    paths = sorted(_APPEARANCE_FIXTURES.glob("*.html"))
    assert len(paths) >= 18, f"appearance fixtures missing from {_APPEARANCE_FIXTURES}"
    return {
        path.stem: _deliver_html(
            api_client, dovecot_endpoint, rendering_account["id"], rendering_account["email"],
            inbox_folder["id"], f"Appearance {path.stem}", path.read_text(encoding="utf-8"),
        )
        for path in paths
    }


class TestMailInDarkTheme:
    """In the dark theme a mail is drawn dark with every colour it declared
    paired: text readable as written stays readable, regions dark or vivid
    as written keep their colours, and the per-message switch recolours in
    place."""

    def test_every_fixture_stays_readable_and_switches_without_moving(
        self,
        browser: Browser,
        app_server: str,
        rendering_account: dict[str, Any],
        appearance_mails: dict[str, dict[str, Any]],
    ) -> None:
        context = _dark_page(browser)
        page = context.new_page()
        failures: list[str] = []
        try:
            for name, mail in appearance_mails.items():
                body = _open_message(page, app_server, rendering_account, mail["id"])
                to_original = page.get_by_role("button", name="Show original colours", exact=True)
                expect(to_original).to_be_visible(timeout=10_000)
                assert _root_background(body) == _DARK_CANVAS, name

                dark = body.evaluate(_MEASURE_JS)
                to_original.click()
                to_dark = page.get_by_role("button", name="Show in dark", exact=True)
                expect(to_dark).to_be_visible(timeout=10_000)
                light = body.evaluate(_MEASURE_JS)
                to_dark.click()
                expect(to_original).to_be_visible(timeout=10_000)

                assert light["texts"], f"{name}: no text measured"
                assert len(light["texts"]) == len(dark["texts"]), name
                for lit, drk in zip(light["texts"], dark["texts"], strict=True):
                    if lit["contrast"] >= 3 and drk["contrast"] < 3:
                        failures.append(
                            f"{name}: {lit['text'][:40]!r} {lit['contrast']:.2f} in light, "
                            f"{drk['contrast']:.2f} in dark"
                        )
                moved = sum(
                    1 for a, b in zip(light["boxes"], dark["boxes"], strict=True)
                    if abs(a - b) > 0.5
                )
                if moved:
                    failures.append(f"{name}: {moved} box edges moved on switching")
        finally:
            context.close()
        assert not failures, "\n".join(failures)

    def test_the_shipping_notice_kind_is_light_text_on_a_dark_pane(
        self,
        browser: Browser,
        app_server: str,
        rendering_account: dict[str, Any],
        appearance_mails: dict[str, dict[str, Any]],
    ) -> None:
        """Black text declaring a transparent background next to it: the
        shape that once opened as black on black."""
        context = _dark_page(browser)
        page = context.new_page()
        try:
            body = _open_message(
                page, app_server, rendering_account, appearance_mails["paired-transparent"]["id"],
            )
            _expect_button(page, "Show original colours")
            texts = body.evaluate(_MEASURE_JS)["texts"]
            assert texts
            for text in texts:
                assert _luminance(text["bg"]) < 0.02, text
                assert text["contrast"] >= 4.5, text
        finally:
            context.close()

    def test_a_dark_band_keeps_its_colours(
        self,
        browser: Browser,
        app_server: str,
        rendering_account: dict[str, Any],
        appearance_mails: dict[str, dict[str, Any]],
    ) -> None:
        context = _dark_page(browser)
        page = context.new_page()
        try:
            body = _open_message(
                page, app_server, rendering_account, appearance_mails["white-card-on-grey"]["id"],
            )
            _expect_button(page, "Show original colours")
            footer = body.locator('table[bgcolor="#1f2937"] td')
            band = body.locator('table[bgcolor="#1f2937"]')
            expect(band).to_have_css("background-color", "rgb(31, 41, 55)")
            expect(footer).to_have_css("color", "rgb(229, 231, 235)")
        finally:
            context.close()


    def test_images_get_a_light_halo_only_on_the_darkened_page(
        self,
        browser: Browser,
        app_server: str,
        api_client: httpx.Client,
        dovecot_endpoint: tuple[str, int, int],
        rendering_account: dict[str, Any],
        inbox_folder: dict[str, Any],
    ) -> None:
        """A dark-ink logo on a transparent background would vanish on the
        dark page; a kept dark band, and the original colours, need no
        halo."""
        target = _deliver_html(
            api_client, dovecot_endpoint, rendering_account["id"], rendering_account["email"],
            inbox_folder["id"], "UI image halo test",
            f'<p>Header</p><img alt="Page logo" width="120" height="40" src="{_INK_GIF}">'
            '<table bgcolor="#1f2937"><tr><td><img alt="Band logo" width="120" height="40"'
            f' src="{_INK_GIF}"></td></tr></table>',
        )
        halo = "(el) => getComputedStyle(el).filter"
        context = _dark_page(browser)
        page = context.new_page()
        try:
            body = _open_message(page, app_server, rendering_account, target["id"])
            _expect_button(page, "Show original colours")
            page_logo = body.locator('img[alt="Page logo"]')
            band_logo = body.locator('img[alt="Band logo"]')
            assert "rgba(255, 255, 255" in page_logo.evaluate(halo)
            assert "rgba(255, 255, 255" not in band_logo.evaluate(halo)

            page.get_by_role("button", name="Show original colours", exact=True).click()
            _expect_button(page, "Show in dark")
            assert "rgba(255, 255, 255" not in page_logo.evaluate(halo)
        finally:
            context.close()

    def test_a_mail_too_costly_to_adapt_says_why_it_stays_white(
        self,
        browser: Browser,
        app_server: str,
        api_client: httpx.Client,
        dovecot_endpoint: tuple[str, int, int],
        rendering_account: dict[str, Any],
        inbox_folder: dict[str, Any],
    ) -> None:
        """Hundreds of distinct colours: the server answers it as written,
        and the switch's place says so instead of offering a switch."""
        colours = "".join(f'<b style="color:#{i:06x}">x</b>' for i in range(0, 700 * 991, 991))
        target = _deliver_html(
            api_client, dovecot_endpoint, rendering_account["id"], rendering_account["email"],
            inbox_folder["id"], "UI colour chart test", f"<p>A colour chart</p>{colours}",
        )
        context = _dark_page(browser)
        page = context.new_page()
        try:
            body = _open_message(page, app_server, rendering_account, target["id"])
            expect(page.get_by_text("Can't be shown in dark", exact=True)).to_be_visible(
                timeout=10_000,
            )
            switch = page.get_by_role("button", name="Show original colours", exact=True)
            expect(switch).to_have_count(0)
            host = "(el) => getComputedStyle(el.shadowRoot.host).backgroundColor"
            assert body.evaluate(host) == _WHITE
        finally:
            context.close()


class TestPrinting:
    def test_a_mail_prints_in_its_original_colours_whatever_was_chosen(
        self,
        browser: Browser,
        app_server: str,
        api_client: httpx.Client,
        dovecot_endpoint: tuple[str, int, int],
        rendering_account: dict[str, Any],
        inbox_folder: dict[str, Any],
    ) -> None:
        """Paper takes no backgrounds: light text from the dark drawing would
        print on white. A per-message choice of dark does not win either, and
        the print holds the mail, not the application around it."""
        target = _deliver_html(
            api_client, dovecot_endpoint, rendering_account["id"], rendering_account["email"],
            inbox_folder["id"], "UI print test", '<p style="color:#222222">On paper</p>',
        )
        context = _dark_page(browser, system="light", theme="light")
        page = context.new_page()
        try:
            body = _open_message(page, app_server, rendering_account, target["id"])
            page.get_by_role("button", name="Show in dark", exact=True).click()
            _expect_button(page, "Show original colours")
            assert _root_background(body) == _DARK_CANVAS
            page.emulate_media(media="print")
            expect(body.locator("p")).to_have_css("color", "rgb(34, 34, 34)")
            assert _root_background(body) == _WHITE
            # The page is the mail alone: subject and message, not the
            # window around them.
            expect(page.get_by_role("heading", name="UI print test")).to_be_visible()
            expect(body).to_be_visible()
            expect(page.get_by_role("button", name="Reply", exact=True)).to_be_hidden()
            expect(page.get_by_role("button", name="Find in message", exact=True)).to_be_hidden()
        finally:
            context.close()

class TestPerMessageScheme:
    def test_the_switch_flips_one_mail_and_is_remembered(
        self,
        browser: Browser,
        app_server: str,
        api_client: httpx.Client,
        dovecot_endpoint: tuple[str, int, int],
        rendering_account: dict[str, Any],
        inbox_folder: dict[str, Any],
    ) -> None:
        target = _deliver_html(
            api_client, dovecot_endpoint, rendering_account["id"], rendering_account["email"],
            inbox_folder["id"], "UI scheme switch test",
            '<p style="color:#222222">Ordinary light-assuming mail</p>',
        )
        user_id = api_client.get("/api/me").json()["user_id"]
        context = _dark_page(browser)
        # A choice stored by the earlier per-message canvas toggle is not
        # carried over: it was made against another rendering.
        context.add_init_script(
            f"localStorage.setItem('mail-verdict:message-dark-mode@{user_id}', "
            f"JSON.stringify({{'{target['id']}': 'light'}}))"
        )
        page = context.new_page()
        try:
            body = _open_message(page, app_server, rendering_account, target["id"])
            to_original = page.get_by_role("button", name="Show original colours", exact=True)
            expect(to_original).to_be_visible(timeout=10_000)
            assert _root_background(body) == _DARK_CANVAS

            to_original.click()
            to_dark = page.get_by_role("button", name="Show in dark", exact=True)
            expect(to_dark).to_be_visible(timeout=10_000)
            assert _root_background(body) == _WHITE

            # Collapsing and expanding the message keeps it.
            header = page.locator('[data-testid="thread-message-header"]')
            header.click(position={"x": 3, "y": 3})
            header.click(position={"x": 3, "y": 3})
            expect(to_dark).to_be_visible(timeout=10_000)
            assert _root_background(body) == _WHITE

            # So does reopening it after a reload.
            page.reload()
            body = _open_message(page, app_server, rendering_account, target["id"])
            expect(to_dark).to_be_visible(timeout=10_000)
            assert _root_background(body) == _WHITE
        finally:
            context.close()

    def test_the_switch_answers_enter_and_space_and_the_find_bar_leaves_it_reachable(
        self,
        browser: Browser,
        app_server: str,
        api_client: httpx.Client,
        dovecot_endpoint: tuple[str, int, int],
        rendering_account: dict[str, Any],
        inbox_folder: dict[str, Any],
    ) -> None:
        """A focused button takes Enter as well as Space, also with a message
        open (where Enter otherwise opens the focused row); with the find
        bar open the switch is still there to press."""
        target = _deliver_html(
            api_client, dovecot_endpoint, rendering_account["id"], rendering_account["email"],
            inbox_folder["id"], "UI scheme keys test",
            '<p style="color:#222222">A mail to find a word in</p>',
        )
        context = _dark_page(browser)
        page = context.new_page()
        try:
            body = _open_message(page, app_server, rendering_account, target["id"])
            to_original = page.get_by_role("button", name="Show original colours", exact=True)
            to_dark = page.get_by_role("button", name="Show in dark", exact=True)
            expect(to_original).to_be_visible(timeout=10_000)

            to_original.focus()
            page.keyboard.press("Enter")
            expect(to_dark).to_be_focused(timeout=10_000)
            assert _root_background(body) == _WHITE
            page.keyboard.press("Space")
            expect(to_original).to_be_focused(timeout=10_000)
            assert _root_background(body) == _DARK_CANVAS

            page.get_by_role("button", name="Find in message", exact=True).click()
            page.get_by_role("textbox", name="Find in message").fill("word")
            to_original.click(timeout=10_000)
            expect(to_dark).to_be_visible(timeout=10_000)
        finally:
            context.close()

    def test_enter_opens_the_focused_row_while_a_sidebar_folder_has_focus(
        self,
        browser: Browser,
        app_server: str,
        api_client: httpx.Client,
        dovecot_endpoint: tuple[str, int, int],
        rendering_account: dict[str, Any],
        inbox_folder: dict[str, Any],
    ) -> None:
        """Only a control inside the open conversation takes Enter as a
        press. A folder clicked a moment ago keeps focus, and Enter still
        opens the row the list has focused rather than pressing the folder
        again."""
        _deliver_html(
            api_client, dovecot_endpoint, rendering_account["id"], rendering_account["email"],
            inbox_folder["id"], "UI enter after a folder click", "<p>Opened by Enter</p>",
        )
        context = _dark_page(browser)
        page = context.new_page()
        try:
            page.goto(app_server)
            select_account(page, rendering_account)
            inbox = folder_button(page, inbox_folder["id"])
            inbox.click()
            expect(inbox).to_be_focused(timeout=10_000)
            first = page.locator('[data-testid="mail-row"]').first
            expect(first).to_be_visible(timeout=15_000)
            first_id = first.get_attribute("data-mail-id")
            assert first_id

            page.keyboard.press("j")
            page.keyboard.press("Enter")
            expect(
                page.locator(f'[data-testid="thread-message"][data-message-id="{first_id}"]')
            ).to_be_visible(timeout=15_000)
        finally:
            context.close()

    def test_the_switch_is_offered_in_the_light_theme_too(
        self,
        browser: Browser,
        app_server: str,
        api_client: httpx.Client,
        dovecot_endpoint: tuple[str, int, int],
        rendering_account: dict[str, Any],
        inbox_folder: dict[str, Any],
    ) -> None:
        target = _deliver_html(
            api_client, dovecot_endpoint, rendering_account["id"], rendering_account["email"],
            inbox_folder["id"], "UI scheme light theme test",
            '<p style="color:#222222">Shown as written</p>',
        )
        context = _dark_page(browser, system="dark", theme="light")
        page = context.new_page()
        try:
            body = _open_message(page, app_server, rendering_account, target["id"])
            to_dark = page.get_by_role("button", name="Show in dark", exact=True)
            expect(to_dark).to_be_visible(timeout=10_000)
            assert _root_background(body) == _WHITE
            to_dark.click()
            _expect_button(page, "Show original colours")
            assert _root_background(body) == _DARK_CANVAS
        finally:
            context.close()

    def test_turning_off_darkened_mail_changes_an_open_mail_without_a_reload(
        self,
        browser: Browser,
        app_server: str,
        api_client: httpx.Client,
        dovecot_endpoint: tuple[str, int, int],
        rendering_account: dict[str, Any],
        inbox_folder: dict[str, Any],
    ) -> None:
        target = _deliver_html(
            api_client, dovecot_endpoint, rendering_account["id"], rendering_account["email"],
            inbox_folder["id"], "UI darkens mail setting test",
            '<p style="color:#222222">Follows the setting</p>',
        )
        context = _dark_page(browser)
        page = context.new_page()
        try:
            body = _open_message(page, app_server, rendering_account, target["id"])
            _expect_button(page, "Show original colours")
            assert _root_background(body) == _DARK_CANVAS
            page.evaluate("window.__sameDocument = true")

            page.get_by_role("link", name="Settings").click()
            page.get_by_role("link", name="Appearance").click()
            darkens = page.get_by_role("switch", name="Dark theme also darkens mail")
            expect(darkens).to_be_checked(timeout=10_000)
            darkens.click()
            expect(darkens).not_to_be_checked()
            page.go_back()
            page.go_back()

            _expect_button(page, "Show in dark")
            body = page.locator('[data-testid="email-body"]')
            assert _root_background(body) == _WHITE
            assert page.evaluate("window.__sameDocument") is True
        finally:
            context.close()


class TestSenderAvatar:
    """A sender with no matching address-book contact gets initials --
    derived from the display name, with no network request of any kind.
    A sender who does match one gets that contact's photo instead, when it
    has one: an embedded photo with no request of its own, a remote photo
    URL only once the sender is allowlisted the same way any other remote
    image is. Never a lookup keyed by address against an unrelated third
    party (Gravatar) -- that was considered and rejected, since it would
    tell that party a message from the address was opened, for every
    sender, whether or not the sender is allowlisted."""

    def test_a_sender_gets_initials_and_no_network_request_at_all(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        dovecot_endpoint: tuple[str, int, int],
        rendering_account: dict[str, Any],
        inbox_folder: dict[str, Any],
    ) -> None:
        target = _deliver_html(
            api_client, dovecot_endpoint, rendering_account["id"], rendering_account["email"],
            inbox_folder["id"], "UI avatar privacy test",
            "<p>hello</p>",
            sender="Avatar Sender <avatar-sender@example.com>",
        )

        third_party_requests: list[str] = []

        def _record(req: object) -> None:
            url = req.url  # type: ignore[attr-defined]
            if not url.startswith(app_server):
                third_party_requests.append(url)

        page.on("request", _record)

        page.goto(app_server)
        select_account(page, rendering_account)
        mail_row(page, target["id"]).click()

        expect(page.locator('[data-testid="email-body"]')).to_be_visible(timeout=15_000)
        header = page.locator('[data-testid="thread-message-header"]')
        fallback = header.locator('[data-slot="avatar-fallback"]')
        expect(fallback).to_have_text("AS", timeout=10_000)
        assert third_party_requests == [], f"unexpected third-party request: {third_party_requests}"

    def test_a_sender_matching_a_contact_with_an_embedded_photo_gets_it_as_the_avatar(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        dovecot_endpoint: tuple[str, int, int],
        rendering_account: dict[str, Any],
        inbox_folder: dict[str, Any],
        avatar_addressbook: dict[str, Any],
    ) -> None:
        sender_email = "photo-sender@example.com"
        # A real GIF, not fabricated bytes -- the browser must actually
        # decode this as an image for the avatar to render it rather than
        # falling back to initials on a load error.
        photo_data_url = _TINY_GIF
        created = api_client.post(
            "/api/contacts",
            json={
                "addressbook_id": avatar_addressbook["id"],
                "summary": "Photo Sender",
                "emails": [{"email": sender_email}],
                "photo_data_url": photo_data_url,
            },
        )
        assert created.status_code == 201, created.text

        target = _deliver_html(
            api_client, dovecot_endpoint, rendering_account["id"], rendering_account["email"],
            inbox_folder["id"], "UI avatar photo test",
            "<p>hello</p>",
            sender=f"Photo Sender <{sender_email}>",
        )

        page.goto(app_server)
        select_account(page, rendering_account)
        mail_row(page, target["id"]).click()

        expect(page.locator('[data-testid="email-body"]')).to_be_visible(timeout=15_000)
        header = page.locator('[data-testid="thread-message-header"]')
        photo = header.locator('[data-slot="avatar-image"]')
        expect(photo).to_be_visible(timeout=10_000)
        # An embedded photo is served from this application's own endpoint,
        # never inline -- rendering the raw data URL in the DOM would carry
        # the photo's bytes into every page load rather than a cacheable,
        # separately-fetched request.
        contact_id = created.json()["id"]
        assert photo.get_attribute("src") == f"/api/contacts/{contact_id}/photo"

    def test_a_matching_contacts_embedded_photo_shows_in_the_mail_list_row_too(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        dovecot_endpoint: tuple[str, int, int],
        rendering_account: dict[str, Any],
        inbox_folder: dict[str, Any],
        avatar_addressbook: dict[str, Any],
    ) -> None:
        """The reading pane isn't the only place a sender's avatar shows --
        the mail list row does too, read from one bulk photo index rather
        than a request of its own (see mail-list-item.tsx)."""
        sender_email = "list-photo-sender@example.com"
        created = api_client.post(
            "/api/contacts",
            json={
                "addressbook_id": avatar_addressbook["id"],
                "summary": "List Photo Sender",
                "emails": [{"email": sender_email}],
                "photo_data_url": _TINY_GIF,
            },
        )
        assert created.status_code == 201, created.text
        contact_id = created.json()["id"]

        target = _deliver_html(
            api_client, dovecot_endpoint, rendering_account["id"], rendering_account["email"],
            inbox_folder["id"], "UI list avatar photo test",
            "<p>hello</p>",
            sender=f"List Photo Sender <{sender_email}>",
        )

        page.goto(app_server)
        select_account(page, rendering_account)

        row = mail_row(page, target["id"])
        expect(row).to_be_visible(timeout=15_000)
        photo = row.locator('[data-slot="avatar-image"]')
        expect(photo).to_be_visible(timeout=10_000)
        # The index's photo_url for an embedded photo is this application's
        # own same-origin endpoint, not the raw data: URI -- keeps the bulk
        # index itself free of photo bytes (see get_photo_index).
        assert photo.get_attribute("src") == f"/api/contacts/{contact_id}/photo"

        streamed = api_client.get(f"/api/contacts/{contact_id}/photo")
        assert streamed.status_code == 200
        assert streamed.headers["content-type"] == "image/gif"
        assert streamed.content == base64.b64decode(_TINY_GIF.split(",", 1)[1])


_AVATAR_SCALE_MAILBOX_SIZE = 1200


@pytest.fixture(scope="module")
def avatar_scale_mailbox(postgres_url: str) -> tuple[str, str]:
    """A bare account with `_AVATAR_SCALE_MAILBOX_SIZE` messages spread
    across 50 distinct senders (`seed_large_mailbox`'s own convention),
    to prove the photo index against a mailbox large enough that the
    client never holds every row -- the same scale
    test_mail_selection_scale_ui.py uses for the same reason. Bridged
    through its own thread the way that module's `big_mailbox` fixture
    is, for the same reason: Playwright's sync API makes a loop appear
    "running" on the main thread for the duration of the browser
    fixtures, and asyncio.run() refuses to nest inside one already
    running."""

    async def _seed() -> tuple[str, str]:
        connection = DatabaseConnection(
            DatabaseConfig(url=postgres_url, pool_size=2, max_overflow=0, reserved_for_requests=0)
        )
        await connection.init()
        try:
            async with connection.session() as session:
                account_id, _folder_id, _message_ids = await build_large_mailbox(
                    session, _AVATAR_SCALE_MAILBOX_SIZE,
                )
                await session.commit()
        finally:
            await connection.close()
        return str(account_id), f"large-mailbox-{account_id}"

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, _seed()).result()


class TestAvatarPhotoIndexAtScale:
    """The photo index exists specifically so a virtualized list over many
    thousand messages never ties a network call to a row entering the
    viewport -- proven here against the scale the concern is about,
    rather than against the handful of rows the other tests in this
    module seed."""

    def test_one_request_serves_the_whole_scroll_and_virtualization_still_holds(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        avatar_addressbook: dict[str, Any],
        avatar_scale_mailbox: tuple[str, str],
    ) -> None:
        account_id, account_name = avatar_scale_mailbox
        # seed_large_mailbox cycles 50 senders as sender{n}@example.com;
        # matching one of them puts a real photo on roughly 1 row in 50
        # without needing this test to control individual messages.
        created = api_client.post(
            "/api/contacts",
            json={
                "addressbook_id": avatar_addressbook["id"],
                "summary": "Scale Sender",
                "emails": [{"email": "sender0@example.com"}],
                "photo_data_url": _TINY_GIF,
            },
        )
        assert created.status_code == 201, created.text

        photo_index_requests: list[str] = []

        def _record(req: Request) -> None:
            if "/contacts/photo-index" in req.url:
                photo_index_requests.append(req.url)

        page.on("request", _record)

        page.goto(app_server)
        select_account(page, {"name": account_name})

        rows = page.locator('[data-testid="mail-row"]')
        expect(rows.first).to_be_visible(timeout=15_000)
        assert len(photo_index_requests) == 1, photo_index_requests

        # Scroll deep enough to unload and remount rows repeatedly -- the
        # same "hover the list, 30 wheel steps of 4000px" shape
        # test_mail_selection_scale_ui.py uses to prove virtualization
        # survives a long scroll (the hover matters: a wheel event
        # targets whatever is under the pointer, not the page as a
        # whole). One row in 50 matches the seeded contact, so a
        # virtualized DOM shows it only while that row happens to be
        # mounted -- checked after every step rather than assuming it
        # lands in view at either endpoint.
        rows.first.hover()
        photo = rows.locator('[data-slot="avatar-image"]').first
        seen_the_photo = photo.count() > 0
        for _ in range(30):
            page.mouse.wheel(0, 4000)
            seen_the_photo = seen_the_photo or photo.count() > 0
        mounted_at_bottom = rows.count()
        assert mounted_at_bottom < 60, (
            f"{mounted_at_bottom} mail rows mounted at once -- virtualization "
            "looks broken, not just a wide viewport"
        )
        assert len(photo_index_requests) == 1, (
            f"expected exactly one photo-index request for the whole scroll, got "
            f"{len(photo_index_requests)}: {photo_index_requests}"
        )

        for _ in range(30):
            page.mouse.wheel(0, -4000)
            seen_the_photo = seen_the_photo or photo.count() > 0
        expect(rows.first).to_be_visible(timeout=10_000)
        assert len(photo_index_requests) == 1, photo_index_requests
        assert seen_the_photo, "the seeded contact's photo never appeared across the scroll"

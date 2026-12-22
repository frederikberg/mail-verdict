"""
The outbound HTML path against a real database: a compose POST stores
sanitised body_html, refuses HTML with no text alternative and a send with
no recipient at all, restores a quoted image's display-only placeholder to
a real URL before it reaches the row, and a message's own quote endpoint
turns its raw body_html/body_text into the shape the composer renders
locally.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from unittest.mock import Mock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.api.mails import router as mails_router
from mail_verdict.api.outbox import router as outbox_router
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import ImageException, ImageExceptionType, Outbox
from tests.helpers.auth import act_as_owner_of_everything


@pytest.fixture()
def client(migrated_db: DatabaseConnection) -> Iterator[TestClient]:
    app = FastAPI()
    app.include_router(outbox_router)
    app.include_router(mails_router)
    act_as_owner_of_everything(app, migrated_db)
    with TestClient(app) as c:
        yield c


async def _insert_account(session: AsyncSession) -> uuid.UUID:
    account_id = uuid.uuid4()
    await session.execute(
        text(
            "INSERT INTO accounts (id, name, imap_host, imap_port, imap_user, imap_password) "
            "VALUES (:id, :name, 'imap.example.com', 993, 'user@example.com', "
            "'\\x00' || convert_to('pw', 'UTF8'))"
        ),
        {"id": account_id, "name": f"acct-{account_id}"},
    )
    return account_id


async def _seed_account(migrated_db: DatabaseConnection) -> uuid.UUID:
    async with migrated_db.session() as session:
        account_id = await _insert_account(session)
        await session.commit()
    return account_id


async def _seed_account_with_message(
    migrated_db: DatabaseConnection, body_html: str | None, body_text: str | None,
    from_addr: str | None = None,
) -> tuple[uuid.UUID, uuid.UUID]:
    async with migrated_db.session() as session:
        account_id = await _insert_account(session)
        folder_id = uuid.uuid4()
        message_id = uuid.uuid4()
        await session.execute(
            text(
                "INSERT INTO folders (id, account_id, imap_name, special_use) "
                "VALUES (:id, :account_id, 'INBOX', NULL)"
            ),
            {"id": folder_id, "account_id": account_id},
        )
        await session.execute(
            text(
                "INSERT INTO messages "
                "(id, account_id, folder_id, imap_uid, thread_id, message_id, subject, "
                "from_addr, body_html, body_text) "
                "VALUES (:id, :account_id, :folder_id, 1, :thread_id, :message_id, 'Original', "
                ":from_addr, :body_html, :body_text)"
            ),
            {
                "id": message_id, "account_id": account_id, "folder_id": folder_id,
                "thread_id": uuid.uuid4(), "message_id": f"<{message_id}@example.com>",
                "from_addr": from_addr, "body_html": body_html, "body_text": body_text,
            },
        )
        await session.commit()
    return account_id, message_id


async def _allowlist_sender(
    migrated_db: DatabaseConnection, account_id: uuid.UUID, email: str,
) -> None:
    async with migrated_db.session() as session:
        session.add(
            ImageException(
                account_id=account_id, exception_type=ImageExceptionType.SENDER, value=email,
            )
        )
        await session.commit()


async def _outbox_body_html(migrated_db: DatabaseConnection, outbox_id: uuid.UUID) -> str | None:
    async with migrated_db.session() as session:
        return await session.scalar(select(Outbox.body_html).where(Outbox.id == outbox_id))


_OUTBOX_TARGET = "mail_verdict.api.outbox.get_db_connection"
_MAILS_TARGET = "mail_verdict.api.mails.get_db_connection"


class TestOutboxHtmlSanitisation:
    def test_body_html_is_sanitised_before_it_reaches_the_row(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        account_id = client.portal.call(_seed_account, migrated_db)
        with patch(_OUTBOX_TARGET, return_value=migrated_db):
            resp = client.post(
                "/outbox",
                json={
                    "account_id": str(account_id), "kind": "draft",
                    "to": ["them@example.com"], "subject": "hi",
                    "body_text": "hi",
                    "body_html": '<p class="x" onclick="y()">hi</p><script>bad()</script>',
                },
            )
        assert resp.status_code == 201, resp.text
        stored = client.portal.call(_outbox_body_html, migrated_db, uuid.UUID(resp.json()["id"]))
        assert stored is not None
        assert "class=" not in stored
        assert "onclick" not in stored
        assert "<script" not in stored
        assert "hi" in stored

    def test_body_html_without_body_text_is_refused(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        account_id = client.portal.call(_seed_account, migrated_db)
        with patch(_OUTBOX_TARGET, return_value=migrated_db):
            resp = client.post(
                "/outbox",
                json={
                    "account_id": str(account_id), "kind": "draft",
                    "to": ["them@example.com"], "subject": "hi",
                    "body_html": "<p>hi</p>",
                },
            )
        assert resp.status_code == 400, resp.text

    def test_plain_text_only_is_unaffected(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """A producer that never adopts body_html -- MCP's send/draft
        tools among them -- behaves exactly as before this path existed."""
        account_id = client.portal.call(_seed_account, migrated_db)
        with patch(_OUTBOX_TARGET, return_value=migrated_db):
            resp = client.post(
                "/outbox",
                json={
                    "account_id": str(account_id), "kind": "draft",
                    "to": ["them@example.com"], "subject": "hi", "body_text": "hi",
                },
            )
        assert resp.status_code == 201, resp.text
        stored = client.portal.call(_outbox_body_html, migrated_db, uuid.UUID(resp.json()["id"]))
        assert stored is None

    def test_a_quoted_images_display_placeholder_is_restored_before_it_reaches_the_row(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """The quote endpoint may hand the composer a reply's image as a
        display-only data-x-src placeholder when the quoted sender is not
        allowlisted (see TestMessageQuote) -- restoring it here, on every
        outbox row whether sent immediately or only saved as a draft, is
        what lets whoever this reaches still see it, independent of
        whether this account has ever allowlisted the original sender."""
        account_id = client.portal.call(_seed_account, migrated_db)
        html = '<p>fwd</p><img data-x-src="https://sender.example/pic.png">'
        with patch(_OUTBOX_TARGET, return_value=migrated_db):
            resp = client.post(
                "/outbox",
                json={
                    "account_id": str(account_id), "kind": "draft",
                    "to": ["them@example.com"], "subject": "hi",
                    "body_text": "fwd", "body_html": html,
                },
            )
        assert resp.status_code == 201, resp.text
        stored = client.portal.call(_outbox_body_html, migrated_db, uuid.UUID(resp.json()["id"]))
        assert stored is not None
        assert 'src="https://sender.example/pic.png"' in stored
        assert "data-x-src" not in stored

    def test_a_checklist_reaches_the_row_as_ticked_and_unticked_items(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """What the composer serialises is a checkbox input, which no mail
        client renders and which this allowlist drops -- so without a
        substitution a ticked item and an unticked one arrive byte for
        byte the same, as an ordinary bullet list."""
        account_id = client.portal.call(_seed_account, migrated_db)
        html = (
            '<ul data-type="taskList">'
            '<li data-checked="true" data-type="taskItem">'
            '<label><input type="checkbox" checked="checked"><span></span></label>'
            "<div><p>done thing</p></div></li>"
            '<li data-checked="false" data-type="taskItem">'
            '<label><input type="checkbox"><span></span></label>'
            "<div><p>open thing</p></div></li></ul>"
        )
        with patch(_OUTBOX_TARGET, return_value=migrated_db):
            resp = client.post(
                "/outbox",
                json={
                    "account_id": str(account_id), "kind": "draft",
                    "to": ["them@example.com"], "subject": "hi",
                    "body_text": "- [x] done thing\n- [ ] open thing",
                    "body_html": html,
                },
            )
        assert resp.status_code == 201, resp.text
        stored = client.portal.call(_outbox_body_html, migrated_db, uuid.UUID(resp.json()["id"]))
        assert stored is not None
        assert "<li>\u2611\u00a0done thing</li>" in stored, stored
        assert "<li>\u2610\u00a0open thing</li>" in stored, stored
        assert "data-checked" not in stored

    def test_a_nested_checklist_keeps_its_nesting_and_every_glyph(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """An item's nested list sits inside the same div as its paragraph,
        so unwrapping the item must not pair the paragraph with a later
        item's end tags: each level arrives as a list item with its glyph
        and no stray wrapper, however deep."""

        def item(checked: str, text: str, nested: str = "") -> str:
            return (
                f'<li data-checked="{checked}" data-type="taskItem">'
                '<label><input type="checkbox"><span></span></label>'
                f"<div><p>{text}</p>{nested}</div></li>"
            )

        def tasks(*items: str) -> str:
            return '<ul data-type="taskList">' + "".join(items) + "</ul>"

        html = tasks(
            item("false", "parent", tasks(
                item("true", "child", tasks(item("false", "grandchild"))),
                item("false", "second child"),
            )),
            item("true", "sibling"),
        )
        account_id = client.portal.call(_seed_account, migrated_db)
        with patch(_OUTBOX_TARGET, return_value=migrated_db):
            resp = client.post(
                "/outbox",
                json={
                    "account_id": str(account_id), "kind": "draft",
                    "to": ["them@example.com"], "subject": "hi",
                    "body_text": "nested", "body_html": html,
                },
            )
        assert resp.status_code == 201, resp.text
        stored = client.portal.call(_outbox_body_html, migrated_db, uuid.UUID(resp.json()["id"]))
        assert stored == (
            "<ul><li>\u2610\u00a0parent"
            "<ul><li>\u2611\u00a0child<ul><li>\u2610\u00a0grandchild</li></ul></li>"
            "<li>\u2610\u00a0second child</li></ul></li>"
            "<li>\u2611\u00a0sibling</li></ul>"
        )


class TestASendNeedsARecipient:
    """A send addressed to nobody cannot leave, and used to be accepted
    with a created status and then fail on its own some seconds later --
    by which time the caller has a success-shaped answer and no reason to
    look again."""

    def test_a_send_with_no_recipient_is_refused_where_it_is_offered(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        account_id = client.portal.call(_seed_account, migrated_db)
        with patch(_OUTBOX_TARGET, return_value=migrated_db):
            resp = client.post(
                "/outbox",
                json={
                    "account_id": str(account_id), "kind": "send",
                    "to": [], "cc": [], "bcc": [],
                    "subject": "nowhere", "body_text": "nowhere",
                },
            )
        assert resp.status_code == 400, resp.text
        assert "recipient" in resp.json()["detail"].lower()

    def test_a_blank_recipient_is_no_recipient(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        account_id = client.portal.call(_seed_account, migrated_db)
        with patch(_OUTBOX_TARGET, return_value=migrated_db):
            resp = client.post(
                "/outbox",
                json={
                    "account_id": str(account_id), "kind": "send",
                    "to": ["   "], "subject": "nowhere", "body_text": "nowhere",
                },
            )
        assert resp.status_code == 400, resp.text

    def test_a_bcc_only_send_is_accepted(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """Blind copy is still a recipient. This one has to reach the
        insert, so it needs the settings this bare app never started --
        the refusals above answer before settings are ever consulted."""
        account_id = client.portal.call(_seed_account, migrated_db)
        settings = Mock()
        settings.get_for_user.return_value = {"undo_send_seconds": 0}
        with patch(_OUTBOX_TARGET, return_value=migrated_db), patch(
            "mail_verdict.api.outbox.get_settings_service", return_value=settings,
        ):
            resp = client.post(
                "/outbox",
                json={
                    "account_id": str(account_id), "kind": "send",
                    "to": [], "bcc": ["them@example.com"],
                    "subject": "hi", "body_text": "hi",
                },
            )
        assert resp.status_code == 201, resp.text

    def test_a_draft_with_no_recipient_is_still_accepted(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        account_id = client.portal.call(_seed_account, migrated_db)
        with patch(_OUTBOX_TARGET, return_value=migrated_db):
            resp = client.post(
                "/outbox",
                json={
                    "account_id": str(account_id), "kind": "draft",
                    "to": [], "subject": "later", "body_text": "later",
                },
            )
        assert resp.status_code == 201, resp.text


class TestDraftQuoteRoundTrip:
    def test_a_saved_quote_still_carries_its_marker_and_cite_type_after_storage(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """The shape the compose editor's quotedMessage node needs back to
        reconstruct itself on reopening a draft -- both attributes have to
        survive being sanitised once at save time, since the quote
        endpoint sanitises again on every reopen."""
        account_id = client.portal.call(_seed_account, migrated_db)
        html = (
            '<p>reply text</p>'
            '<div data-quoted-message="true" class="gmail_quote">'
            '<div class="gmail_attr">On x wrote:</div>'
            '<blockquote type="cite" class="gmail_quote">quoted</blockquote>'
            '</div>'
        )
        with patch(_OUTBOX_TARGET, return_value=migrated_db):
            resp = client.post(
                "/outbox",
                json={
                    "account_id": str(account_id), "kind": "draft",
                    "to": ["them@example.com"], "subject": "hi",
                    "body_text": "reply text", "body_html": html,
                },
            )
        assert resp.status_code == 201, resp.text
        stored = client.portal.call(_outbox_body_html, migrated_db, uuid.UUID(resp.json()["id"]))
        assert stored is not None
        assert 'data-quoted-message="true"' in stored
        assert 'type="cite"' in stored
        assert 'class="gmail_quote"' in stored


class TestMessageQuote:
    def test_quotes_the_raw_html_body_sanitised(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        html = '<p style="color:red">hello</p><script>bad()</script>'
        _, message_id = client.portal.call(
            _seed_account_with_message, migrated_db, html, "hello",
        )
        with patch(_MAILS_TARGET, return_value=migrated_db):
            resp = client.get(f"/messages/{message_id}/quote")
        assert resp.status_code == 200, resp.text
        out = resp.json()["html"]
        assert "hello" in out
        assert "<script" not in out
        assert "color:red" not in out

    def test_a_remote_image_quotes_as_a_placeholder_when_the_sender_is_not_allowlisted(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """Rendered locally by the composer's quote node, so an
        unrewritten remote URL here would fetch on every reply, reply-all,
        forward and reopened draft regardless of consent -- the same rule
        the reading pane already applies, reused here."""
        html = '<p>see</p><img src="https://sender.example/pic.png">'
        _, message_id = client.portal.call(
            _seed_account_with_message, migrated_db, html, "see", "sender@example.com",
        )
        with patch(_MAILS_TARGET, return_value=migrated_db):
            resp = client.get(f"/messages/{message_id}/quote")
        out = resp.json()["html"]
        assert '<img data-x-src="https://sender.example/pic.png">' in out
        assert '<img src="https://sender.example/pic.png">' not in out

    def test_a_remote_image_quotes_as_its_own_url_once_the_sender_is_allowlisted(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        html = '<p>see</p><img src="https://sender.example/pic.png">'
        account_id, message_id = client.portal.call(
            _seed_account_with_message, migrated_db, html, "see", "sender@example.com",
        )
        client.portal.call(_allowlist_sender, migrated_db, account_id, "sender@example.com")
        with patch(_MAILS_TARGET, return_value=migrated_db):
            resp = client.get(f"/messages/{message_id}/quote")
        out = resp.json()["html"]
        assert '<img src="https://sender.example/pic.png">' in out
        assert "data-x-src" not in out


async def _attach_inline_image(
    migrated_db: DatabaseConnection, message_id: uuid.UUID, content_id: str,
) -> uuid.UUID:
    attachment_id = uuid.uuid4()
    async with migrated_db.session() as session:
        await session.execute(
            text(
                "INSERT INTO attachments "
                "(id, message_id, filename, content_type, size_bytes, content_id, data) "
                "VALUES (:id, :message_id, 'pic.png', 'image/png', 3, :content_id, 'png')"
            ),
            {"id": attachment_id, "message_id": message_id, "content_id": content_id},
        )
        await session.commit()
    return attachment_id


class TestReopenedDraftKeepsInlineImages:
    """A reopened draft's own inline images come back as cid: references
    the client can attach again: the quote keeps them, and the message's
    attachment names the same content id."""

    def test_the_quote_keeps_its_own_cid_image_and_the_attachment_names_its_content_id(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        html = '<p>see</p><img src="cid:img1@example.com"><img src="cid:elsewhere@example.com">'
        _, message_id = client.portal.call(
            _seed_account_with_message, migrated_db, html, "see",
        )
        attachment_id = client.portal.call(
            _attach_inline_image, migrated_db, message_id, "<img1@example.com>",
        )
        with patch(_MAILS_TARGET, return_value=migrated_db):
            quote = client.get(
                f"/messages/{message_id}/quote", params={"keep_inline_images": "true"},
            )
            detail = client.get(f"/messages/{message_id}")

        assert quote.status_code == 200, quote.text
        out = quote.json()["html"]
        assert '<img src="cid:img1@example.com">' in out
        assert "elsewhere@example.com" not in out
        assert detail.status_code == 200, detail.text
        attachment = next(a for a in detail.json()["attachments"] if a["id"] == str(attachment_id))
        assert attachment["content_id"] == "img1@example.com"

    def test_a_reply_quote_still_drops_it(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        html = '<p>see</p><img src="cid:img2@example.com">'
        _, message_id = client.portal.call(
            _seed_account_with_message, migrated_db, html, "see",
        )
        client.portal.call(_attach_inline_image, migrated_db, message_id, "<img2@example.com>")
        with patch(_MAILS_TARGET, return_value=migrated_db):
            resp = client.get(f"/messages/{message_id}/quote")
        assert "<img" not in resp.json()["html"]


class TestThreadLoadImagesGate:
    """get_message only restores an allowlisted sender's remote content
    when load_images is also true; get_thread used to restore it
    unconditionally, the moment the sender was allowlisted, with no way
    for a caller to ask for the pre-image state -- the same predicate,
    answered two different ways depending on which endpoint asked. The
    reading pane's own default (no query string at all) keeps behaving
    exactly as it always has."""

    def test_default_behaviour_is_unchanged_for_an_allowlisted_sender(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        html = '<p>see</p><img src="https://sender.example/pic.png">'
        account_id, message_id = client.portal.call(
            _seed_account_with_message, migrated_db, html, "see", "sender@example.com",
        )
        client.portal.call(_allowlist_sender, migrated_db, account_id, "sender@example.com")
        with patch(_MAILS_TARGET, return_value=migrated_db):
            resp = client.get(f"/messages/{message_id}/thread")
        assert resp.status_code == 200, resp.text
        out = resp.json()["messages"][0]["body_html"]
        assert 'src="https://sender.example/pic.png"' in out
        assert "data-x-src" not in out

    def test_load_images_false_still_withholds_it(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        html = '<p>see</p><img src="https://sender.example/pic.png">'
        account_id, message_id = client.portal.call(
            _seed_account_with_message, migrated_db, html, "see", "sender@example.com",
        )
        client.portal.call(_allowlist_sender, migrated_db, account_id, "sender@example.com")
        with patch(_MAILS_TARGET, return_value=migrated_db):
            resp = client.get(f"/messages/{message_id}/thread", params={"load_images": "false"})
        assert resp.status_code == 200, resp.text
        message = resp.json()["messages"][0]
        assert "src=" not in message["body_html"]
        assert message["images_allowed"] is True  # the sender IS allowlisted --
        assert message["has_blocked_images"] is True  # this render just did not ask for it

    def test_a_cid_image_is_dropped_since_nothing_is_attached_to_the_quote(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        html = '<p>see</p><img src="cid:abc123">'
        _, message_id = client.portal.call(
            _seed_account_with_message, migrated_db, html, "see",
        )
        with patch(_MAILS_TARGET, return_value=migrated_db):
            resp = client.get(f"/messages/{message_id}/quote")
        assert "<img" not in resp.json()["html"]

    def test_a_text_only_message_quotes_as_escaped_html(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        _, message_id = client.portal.call(
            _seed_account_with_message, migrated_db, None, "line one\nline two <b>not bold</b>",
        )
        with patch(_MAILS_TARGET, return_value=migrated_db):
            resp = client.get(f"/messages/{message_id}/quote")
        out = resp.json()["html"]
        assert "line one<br>line two" in out
        assert "&lt;b&gt;" in out

    def test_unknown_message_is_a_404(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        with patch(_MAILS_TARGET, return_value=migrated_db):
            resp = client.get(f"/messages/{uuid.uuid4()}/quote")
        assert resp.status_code == 404

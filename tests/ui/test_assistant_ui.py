"""
The Assistant page in a real browser: opening one chat after another and
going back, what a transcript shows of the newer states (receipt rows folded
by the call that made them, why a step failed, a chip whose thing is gone,
a link naming its path and query, a key the server turned down), the two
parts of the assistant's notes, and account setup starting from an address.

No model answers here: the instance has no provider key, so the state route
is stubbed to report the assistant as available, and the chats are written
into the database in the shape the server stores them, which the real routes
then serve.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from playwright.sync_api import Page, Route, expect

from mail_verdict.config.loader import DatabaseConfig
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import (
    AssistantChat,
    AssistantItem,
    AssistantNotes,
    AssistantSecret,
)

_NOW = datetime(2026, 12, 11, 14, 0, tzinfo=UTC)

_INVOICE_LINK = "https://shop.example.org/orders/4411?tab=invoice"
_REFUND_LINK = "https://shop.example.org/orders/4411?tab=refund"
_PROMPT = "Your provider needs an app password."
_FAILED_STEP = (
    "Searching by meaning isn't available on this server right now; search by words instead."
)


def _rows(call_id: str, subjects: list[str]) -> list[dict[str, Any]]:
    return [
        {
            "id": str(uuid.uuid4()),
            "icon": "move",
            "sentence": f"Moved “{subject}” to Newsletters",
            "chips": [{"kind": "mail", "id": str(uuid.uuid4()), "label": subject}],
            "status": "ok",
            "at": _NOW.isoformat(),
            "can_undo": False,
            "call_id": call_id,
        }
        for subject in subjects
    ]


def _filing_items() -> list[tuple[str, dict[str, Any]]]:
    return [
        ("user_message", {"text": "File the newsletters", "chips": [], "attachments": []}),
        (
            "activity",
            {
                "state": "done",
                "summary": "Looked through your mail",
                "steps": [
                    {"id": "s1", "sentence": "Searched your mail for newsletters", "state": "done"},
                    {
                        "id": "s2",
                        "sentence": "Searched by meaning",
                        "state": "failed",
                        "error": _FAILED_STEP,
                    },
                ],
            },
        ),
        (
            "receipt",
            {
                "rows": _rows("call-1", ["Deals", "Week 49", "Sale"])
                + _rows("call-2", ["Late deal", "Digest"])
            },
        ),
        (
            "assistant_text",
            {
                "text": (
                    f"The order is [here]({_INVOICE_LINK}) and its refund [there]({_REFUND_LINK}). "
                    "The climbing event [[chip:0]] was deleted meanwhile."
                ),
                "chips": [
                    {
                        "kind": "event",
                        "id": str(uuid.uuid4()),
                        "label": "Climbing with Lena",
                        "missing": True,
                        "collection_id": str(uuid.uuid4()),
                    }
                ],
                "sources": [],
                "streaming": False,
            },
        ),
    ]


def _setup_items() -> list[tuple[str, dict[str, Any]]]:
    return [
        (
            "assistant_text",
            {"text": _PROMPT, "chips": [], "sources": [], "streaming": False},
        ),
        (
            "notice",
            {
                "level": "warning",
                "code": "secret_in_message",
                "text": "What you typed looked like a password, so it was kept in the key field.",
            },
        ),
    ]


def _chat(
    owner_id: uuid.UUID,
    title: str,
    starter: dict[str, Any],
    items: list[tuple[str, dict[str, Any]]],
    secrets: list[tuple[str, str]],
) -> tuple[str, Any]:
    """The chat's id and the coroutine function that writes it."""
    chat = AssistantChat(
        id=uuid.uuid4(),
        user_id=owner_id,
        title=title,
        title_source="user",
        starter_kind=starter["kind"],
        starter=starter,
        status="idle",
        preview=title,
        version=len(items),
        next_seq=len(items) + 1,
    )
    rows = [
        AssistantItem(
            id=uuid.uuid4(),
            chat_id=chat.id,
            seq=seq,
            version=seq,
            kind=kind,
            payload=payload,
            fallback_text=title,
            state=payload.get("state"),
        )
        for seq, (kind, payload) in enumerate(items, start=1)
    ]
    keys = [
        AssistantSecret(
            id=uuid.uuid4(),
            chat_id=chat.id,
            name=name,
            state=state,
            encrypted_value=None,
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
        for name, state in secrets
    ]

    async def _write(postgres_url: str) -> None:
        connection = DatabaseConnection(
            DatabaseConfig(url=postgres_url, pool_size=2, max_overflow=0, reserved_for_requests=0)
        )
        await connection.init()
        try:
            async with connection.session() as session:
                session.add(chat)
                await session.flush()
                session.add_all(rows)
                session.add_all(keys)
                await session.commit()
        finally:
            await connection.close()

    return str(chat.id), _write


def _run(postgres_url: str, *seeds: Any) -> None:
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        for write in seeds:
            pool.submit(asyncio.run, write(postgres_url)).result()


@pytest.fixture(scope="module")
def chats(api_client: httpx.Client, postgres_url: str) -> dict[str, str]:
    """Two chats of the owner's: one filing mail, one setting up an account
    whose password the server turned down; and the notes' two parts."""
    owner_id = uuid.UUID(api_client.get("/api/me").json()["user_id"])
    ids: dict[str, str] = {}
    writers = []
    for name, title, starter, items, secrets in (
        ("filing", "Filing newsletters", {"kind": "blank"}, _filing_items(), []),
        (
            "setup",
            "Add anna@example.com",
            {"kind": "setup_mail", "email": "anna@example.com"},
            _setup_items(),
            [("password", "refused")],
        ),
    ):
        ids[name], write = _chat(owner_id, title, starter, items, secrets)
        writers.append(write)

    async def _notes(url: str) -> None:
        connection = DatabaseConnection(
            DatabaseConfig(url=url, pool_size=2, max_overflow=0, reserved_for_requests=0)
        )
        await connection.init()
        try:
            async with connection.session() as session:
                session.add(
                    AssistantNotes(
                        user_id=owner_id,
                        body="Answer me in German.",
                        assistant_body='"Prefers invoices filed under Receipts."',
                    )
                )
                await session.commit()
        finally:
            await connection.close()

    _run(postgres_url, *writers, _notes)
    return ids


@pytest.fixture()
def available(page: Page, api_client: httpx.Client) -> None:
    """The assistant reads as available: the server has no provider key."""
    state = api_client.get("/api/assistant").json()
    state.update(available=True, unavailable_reason=None, setup_unavailable=None)

    def answer(route: Route) -> None:
        route.fulfill(status=200, content_type="application/json", body=json.dumps(state))

    page.route(lambda url: url.endswith("/api/assistant"), answer)


class TestAssistantPageUi:
    def test_opening_one_chat_after_another_changes_the_screen_and_back_returns(
        self,
        page: Page,
        app_server: str,
        chats: dict[str, str],
        available: None,
    ) -> None:
        """A chat clicked in the list must show its transcript, not only
        write its address -- and Back must show the one before."""
        page.goto(f"{app_server}/assistant")
        rows = page.get_by_test_id("assistant-chat-row")
        expect(rows).to_have_count(2, timeout=15_000)

        rows.filter(has_text="Filing newsletters").get_by_role("button").first.click()
        expect(page.get_by_text("File the newsletters", exact=True)).to_be_visible(timeout=15_000)
        assert chats["filing"] in page.url

        rows.filter(has_text="Add anna@example.com").get_by_role("button").first.click()
        expect(page.get_by_text(_PROMPT)).to_be_visible(timeout=15_000)
        expect(page.get_by_text("File the newsletters", exact=True)).to_have_count(0)

        page.go_back()
        expect(page.get_by_text("File the newsletters", exact=True)).to_be_visible(timeout=15_000)
        assert chats["filing"] in page.url

    def test_the_transcript_shows_calls_failures_dead_chips_and_link_queries(
        self,
        page: Page,
        app_server: str,
        chats: dict[str, str],
        available: None,
    ) -> None:
        page.goto(f"{app_server}/assistant?chat={chats['filing']}")

        # Five rows from two calls: two lines, never one line of five.
        expect(page.get_by_text("Moved 3 mails to Newsletters")).to_be_visible(timeout=15_000)
        expect(page.get_by_text("Moved 2 mails to Newsletters")).to_be_visible()

        page.get_by_role("button", name="Looked through your mail").click()
        expect(page.get_by_text(_FAILED_STEP)).to_be_visible()

        # Two links to one site tell apart by what follows the host.
        expect(page.get_by_text("(shop.example.org/orders/4411?tab=invoice)")).to_be_visible()
        expect(page.get_by_text("(shop.example.org/orders/4411?tab=refund)")).to_be_visible()

        dead = page.get_by_title("Climbing with Lena · no longer exists")
        expect(dead).to_be_visible()
        assert dead.evaluate("el => el.tagName") == "SPAN"

    def test_a_refused_password_is_named_and_can_be_entered_again(
        self,
        page: Page,
        app_server: str,
        chats: dict[str, str],
        available: None,
    ) -> None:
        page.goto(f"{app_server}/assistant?chat={chats['setup']}")
        page.get_by_role("button", name="Passwords and other secrets of this chat").click()
        expect(page.get_by_text("Turned down by the server at sign-in", exact=False)).to_be_visible(
            timeout=15_000
        )
        expect(page.get_by_text("entered", exact=False)).to_have_count(0)
        page.get_by_role("button", name="Enter a new value").click()
        field = page.get_by_label("New value for password")
        expect(field).to_be_visible()
        # Save stays inside the popover instead of running past its edge.
        popover = page.locator("[data-slot=popover-content]")
        save = popover.get_by_role("button", name="Save")
        inside = save.evaluate(
            "(el, root) => el.getBoundingClientRect().right"
            " <= root.getBoundingClientRect().right",
            popover.element_handle(),
        )
        assert inside, "Save button is clipped at the right edge of the popover"


class TestAssistantNotesUi:
    def test_the_assistants_own_notes_are_apart_from_the_persons_and_save_alone(
        self,
        page: Page,
        app_server: str,
        chats: dict[str, str],
        api_client: httpx.Client,
    ) -> None:
        page.goto(f"{app_server}/settings/assistant")
        own = page.get_by_label("Notes you wrote for the assistant")
        written = page.get_by_label("What the assistant wrote down itself")
        expect(own).to_have_value("Answer me in German.", timeout=15_000)
        expect(written).to_have_value('"Prefers invoices filed under Receipts."')

        written.fill("")
        page.get_by_role("button", name="Save").nth(1).click()
        expect(written).to_have_value("")
        expect(page.get_by_text("Not saved")).to_have_count(0)

        notes = api_client.get("/api/assistant/notes").json()
        assert notes["assistant_body"] == ""
        assert notes["body"] == "Answer me in German."


class TestAddAccountUi:
    def test_a_mail_account_starts_from_its_address_with_no_password_field(
        self,
        page: Page,
        app_server: str,
        chats: dict[str, str],
        api_client: httpx.Client,
        available: None,
    ) -> None:
        sent: list[dict[str, Any]] = []
        detail = api_client.get(f"/api/assistant/chats/{chats['setup']}").json()

        def create(route: Route) -> None:
            if route.request.method != "POST":
                route.fallback()
                return
            sent.append(route.request.post_data_json)
            route.fulfill(status=201, content_type="application/json", body=json.dumps(detail))

        page.route(lambda url: url.endswith("/api/assistant/chats"), create)
        page.goto(f"{app_server}/settings/accounts/add")
        email = page.get_by_label("Email address")
        expect(email).to_be_visible(timeout=15_000)
        expect(page.get_by_label("Password")).to_have_count(0)

        add = page.get_by_role("button", name="Add account")
        expect(add).to_be_disabled()
        email.fill("anna@example.com")
        add.click()
        expect(page.get_by_text(_PROMPT)).to_be_visible(timeout=15_000)

        assert len(sent) == 1
        assert sent[0]["starter"] == {"kind": "setup_mail", "email": "anna@example.com"}
        assert "text" not in sent[0] and "secrets" not in sent[0]

    def test_a_calendar_server_starts_from_free_text(
        self,
        page: Page,
        app_server: str,
        chats: dict[str, str],
        api_client: httpx.Client,
        available: None,
    ) -> None:
        sent: list[dict[str, Any]] = []
        detail = api_client.get(f"/api/assistant/chats/{chats['setup']}").json()

        def create(route: Route) -> None:
            if route.request.method != "POST":
                route.fallback()
                return
            sent.append(route.request.post_data_json)
            route.fulfill(status=201, content_type="application/json", body=json.dumps(detail))

        page.route(lambda url: url.endswith("/api/assistant/chats"), create)
        page.goto(f"{app_server}/settings/accounts/add?kind=dav")
        words = page.get_by_label("What do you know about the server?")
        expect(words).to_be_visible(timeout=15_000)
        words.fill("My Nextcloud at https://cloud.example.com, user anna")
        page.get_by_role("button", name="Add account").click()
        expect(page.get_by_text(_PROMPT)).to_be_visible(timeout=15_000)

        assert sent[0]["starter"] == {"kind": "setup_dav"}
        assert sent[0]["text"] == "My Nextcloud at https://cloud.example.com, user anna"

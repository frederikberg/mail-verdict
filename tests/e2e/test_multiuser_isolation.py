"""
Two users on one instance, and every route and MCP tool checked against them.

The first tests need no containers: they enumerate what the application
serves and fail on anything nobody has classified (see
tests/e2e/isolation/__init__.py for the kinds and pending.py for what is
still unclassified). The rest build a World -- users A and B, each with a
real mail account and a CalDAV account, B with a delivered message, a
calendar event and a row of everything else a user owns -- and check every
classified route and tool against it as A.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import func, insert, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from mail_verdict.auth.middleware import PUBLIC_PATHS
from mail_verdict.database.models import (
    Alert,
    AssistantAttachment,
    AssistantChat,
    AssistantItem,
    Identity,
    ImageException,
    ImageExceptionType,
    Message,
    Order,
    Outbox,
    OutboxAttachment,
    PendingSend,
    PendingSendAttachment,
    PipelineRevision,
    PipelineRun,
    PushSubscription,
    SyncNotification,
    UnifiedView,
    UnifiedViewFolder,
    Verdict,
    VerdictSource,
)
from mail_verdict.seal.keys import sealing_for
from tests.e2e.helpers import unique_email
from tests.e2e.isolation import (
    UI_ROUTES,
    Check,
    RouteCase,
    World,
    checks,
    composed_app,
    enumerate_routes,
    enumerate_tools,
    fill_path,
    route_cases,
    tool_cases,
)
from tests.e2e.isolation.pending import PENDING_ROUTES, PENDING_TOOLS
from tests.helpers.mcp_http import McpHttpSession
from tests.setup.auth import OWNER_SUBJECT, TestIssuer, bearer
from tests.setup.containers import (
    DOVECOT_ALIAS,
    DOVECOT_IMAP_PORT,
    DOVECOT_PASSWORD,
    RADICALE_ALIAS,
    RADICALE_PORT,
)
from tests.setup.dav_helpers import (
    create_addressbook,
    create_calendar,
    discover,
    put_object,
    sample_contact,
    sample_event,
)
from tests.setup.mail_delivery import build_eml, deliver_message
from tests.setup.stack import Person, Stack

# A 1x1 PNG, base64: B's contact photo.
_PIXEL = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/q842iQAAAABJRU5E"
    "rkJggg=="
)

# Sent as the Authorization header to make a request carry no token at all,
# overriding the owner's token app_client sends by default.
_NO_TOKEN = {"Authorization": ""}


@pytest.fixture()
def served_app() -> Any:
    """The composed app, to enumerate its routes."""
    return composed_app()


def _classified_routes() -> list[str]:
    return [case.route for case in route_cases()]


class TestEverythingIsClassified:
    """Nothing the application serves escapes the harness."""

    def test_every_route_is_classified_exactly_once(self, served_app: Any) -> None:
        served = enumerate_routes(served_app) - UI_ROUTES
        cases = _classified_routes()
        duplicates = sorted(
            {r for r in cases if cases.count(r) > 1} | (set(cases) & PENDING_ROUTES)
        )
        classified = set(cases) | PENDING_ROUTES

        assert not duplicates, f"classified twice: {duplicates}"
        assert not sorted(served - classified), (
            "served but never classified -- add a case for each in an area module of "
            f"tests/e2e/isolation/: {sorted(served - classified)}"
        )
        assert not sorted(classified - served), (
            f"classified but no longer served: {sorted(classified - served)}"
        )

    def test_every_mcp_tool_is_classified_exactly_once(self) -> None:
        served = asyncio.run(enumerate_tools())
        cases = [case.tool for case in tool_cases()]
        duplicates = sorted({t for t in cases if cases.count(t) > 1} | (set(cases) & PENDING_TOOLS))
        classified = set(cases) | PENDING_TOOLS

        assert not duplicates, f"classified twice: {duplicates}"
        assert not sorted(served - classified), (
            f"tools never classified: {sorted(served - classified)}"
        )
        assert not sorted(classified - served), (
            f"classified tools that no longer exist: {sorted(classified - served)}"
        )

    def test_only_the_web_ui_is_served_outside_api_and_mcp(self, served_app: Any) -> None:
        outside = {
            route for route in enumerate_routes(served_app)
            if not route.split(" ", 1)[1].startswith(("/api", "/mcp"))
        }

        assert outside <= UI_ROUTES

    def test_the_public_cases_are_exactly_what_the_gate_lets_through(self) -> None:
        public = {
            case.route.split(" ", 1)[1] for case in route_cases() if case.kind == "public"
        }

        assert public == PUBLIC_PATHS


def _poll(check: Callable[[], Any], what: str, timeout_s: float = 90.0) -> Any:
    deadline = time.monotonic() + timeout_s
    last: Any = None
    while time.monotonic() < deadline:
        last = check()
        if last:
            return last
        time.sleep(1)
    raise TimeoutError(f"{what} did not happen within {timeout_s}s (last: {last!r})")


def _as(token: str) -> dict[str, str]:
    return bearer(token)


def _add_mail_account(client: httpx.Client, token: str, email: str) -> str:
    response = client.post(
        "/api/accounts", headers=_as(token),
        json={
            "name": email, "imap_host": DOVECOT_ALIAS, "imap_port": DOVECOT_IMAP_PORT,
            "imap_user": email, "imap_password": DOVECOT_PASSWORD,
        },
    )
    assert response.status_code == 201, response.text
    account_id: str = response.json()["id"]
    return account_id


def _add_dav_account(client: httpx.Client, token: str, username: str) -> str:
    response = client.post(
        "/api/dav-accounts", headers=_as(token),
        json={
            "name": f"Radicale {username}",
            "discovery_url": f"http://{RADICALE_ALIAS}:{RADICALE_PORT}/",
            "username": username, "password": "unused",
        },
    )
    assert response.status_code == 201, response.text
    dav_account_id: str = response.json()["id"]
    return dav_account_id


async def _seed_owned_rows(postgres_url: str, b: Person, rows: dict[str, Any]) -> None:
    """A row of B's in every area, written with B's keys: what an area's own
    routes make of it is checked, not how it got there."""
    ids = {name: uuid.UUID(value) for name, value in rows.items() if name.endswith("_id")}
    account, message, tag = ids["account_id"], ids["message_id"], rows["tag"]
    of_b: dict[str, Any] = {"user_id": b.user_id}
    engine = create_async_engine(postgres_url)
    make_session = async_sessionmaker(engine, expire_on_commit=False)
    try:
        with b.unsealed(), sealing_for(account):
            async with make_session.begin() as session:
                msg_key = await session.scalar(
                    select(Message.msg_key).where(Message.id == message)
                )
                revision = PipelineRevision(**of_b, document={"stages": []}, note="isolation")
                chat = {"id": ids["assistant_chat_id"], **of_b}
                session.add_all([
                    revision,
                    UnifiedView(id=ids["view_id"], **of_b, name=f"B view {tag}"),
                    Alert(
                        id=ids["alert_id"], **of_b, kind="mail", deliver_at=func.now(),
                        delivered_at=func.now(), dedupe_key=f"isolation:{ids['alert_id']}",
                        account_id=account, message_id=message, folder_id=ids["folder_id"],
                        title=rows["subject"],
                    ),
                    Order(
                        id=ids["order_id"], **of_b, written_at=func.now(),
                        headline={"merchant": f"Merchant {tag}", "subject": rows["subject"]},
                    ),
                    PushSubscription(
                        id=ids["subscription_id"], **of_b, transport="webpush",
                        endpoint=os.urandom(60), endpoint_hash=os.urandom(16),
                        p256dh=os.urandom(60), auth=os.urandom(60),
                    ),
                    Verdict(
                        id=ids["verdict_id"], **of_b, mail_id=message, account_id=account,
                        msg_key=msg_key, from_addr=rows["sender"], is_spam=True,
                        model_used="isolation-model", reasoning=f"Reasoning {tag}",
                        source=VerdictSource.AI,
                    ),
                    PipelineRun(
                        id=ids["run_id"], **of_b, account_id=account, msg_key=msg_key,
                        message_id=message, dedup_key=f"isolation-run-{tag}", origin="live",
                        status="failed", from_addr=rows["sender"],
                        halted_at_stage=f"Run stage {tag}",
                    ),
                    ImageException(
                        id=ids["exception_id"], **of_b, account_id=account,
                        exception_type=ImageExceptionType.SENDER,
                        value=f"images-{tag}@example.com",
                    ),
                    PendingSend(
                        id=ids["pending_send_id"], **of_b, account_id=account,
                        send_after=func.now() + timedelta(days=1),
                        draft={
                            "from": rows["email"], "to": ["x@example.com"],
                            "subject": f"Staged {tag}", "body_text": "staged",
                        },
                    ),
                    Outbox(
                        id=ids["outbox_id"], account_id=account, kind="send", status="dead",
                        draft={
                            "from": rows["email"], "to": ["x@example.com"],
                            "subject": f"Given up {tag}", "body_text": "given up",
                        },
                    ),
                    AssistantChat(
                        **chat, starter_kind="blank",
                        headline={"title": f"B chat {tag}", "preview": f"B chat {tag}"},
                    ),
                ])
                await session.flush()
                session.add_all([
                    UnifiedViewFolder(view_id=ids["view_id"], folder_id=ids["folder_id"]),
                    AssistantItem(
                        id=ids["assistant_item_id"], **of_b, chat_id=chat["id"], seq=1, version=1,
                        kind="user_message", fallback_text=f"B chat {tag}",
                        payload={"text": f"B chat {tag}"},
                    ),
                    AssistantAttachment(
                        id=ids["assistant_attachment_id"], **of_b, chat_id=chat["id"],
                        filename="b.png", content_type="image/png", size_bytes=4, data=b"png!",
                    ),
                    PendingSendAttachment(
                        id=ids["pending_attachment_id"], pending_send_id=ids["pending_send_id"],
                        meta={"filename": f"staged-{tag}.txt", "content_type": "text/plain",
                              "content_id": None},
                        data=b"bytes",
                    ),
                ])
                session.add(OutboxAttachment(
                    id=ids["outbox_attachment_id"], outbox_id=ids["outbox_id"],
                    meta={"filename": f"given-up-{tag}.txt", "content_type": "text/plain",
                          "content_id": None},
                    data=b"bytes",
                ))
                # Written by PostIMAP when the mail server refuses something.
                notification = await session.scalar(
                    insert(SyncNotification).values(
                        account_id=account, action="flag_add", error=f"Notification {tag}",
                        error_class="server_refused", detail={},
                    ).returning(SyncNotification.id)
                )
                # The account was created with its own address as its default
                # identity; the world names that row.
                adopted = await session.execute(
                    update(Identity).values(id=ids["identity_id"])
                    .where(Identity.account_id == account, Identity.is_default)
                )
                assert adopted.rowcount == 1  # type: ignore[attr-defined]
                rows["pipeline_revision"] = str(revision.revision)
                rows["notification_id"] = str(notification)
    finally:
        await engine.dispose()


# What PostIMAP calls a collection and what is in it: the world's names for both.
_DAV_IDS = {
    "calendar": ("calendar_id", "event_id"), "addressbook": ("addressbook_id", "contact_id"),
}


async def _mirrored_dav(postgres_url: str, dav_account_id: str) -> dict[str, str]:
    """The ids of B's one calendar, address book, event and contact, as far as
    PostIMAP has written them."""
    engine = create_async_engine(postgres_url)
    try:
        async with engine.connect() as connection:
            rows = await connection.execute(
                text(
                    "SELECT c.kind, c.id, o.id FROM dav_collections c "
                    "JOIN dav_objects o ON o.collection_id = c.id WHERE c.account_id = :a"
                ), {"a": dav_account_id},
            )
            return {
                name: str(row_id) for kind, *ids in rows
                for name, row_id in zip(_DAV_IDS[kind], ids, strict=True)
            }
    finally:
        await engine.dispose()


@pytest.fixture(scope="module")
def world(
    stack: Stack,
    app_client: httpx.Client,
    auth_issuer: TestIssuer,
    postgres_url: str,
    dovecot_endpoint: tuple[str, int, int],
    radicale_endpoint: tuple[str, int],
) -> World:
    """Users A and B with one mail and one DAV account each, and B's data."""
    tag = uuid.uuid4().hex[:8]
    owner_token = auth_issuer.mint(OWNER_SUBJECT)
    a_person = stack.person(f"isolation-a-{tag}", email=f"a-{tag}@users.test", name="User A")
    b_person = stack.person(f"isolation-b-{tag}", email=f"b-{tag}@users.test", name="User B")
    a_token, b_token = a_person.token, b_person.token
    a_user_id, b_user_id = str(a_person.user_id), str(b_person.user_id)

    a_email, b_email = unique_email("iso-a"), unique_email("iso-b")
    b_subject = f"Isolation secret {tag}"
    b_sender = f"secret-sender-{tag}@example.com"
    host, _imap_port, lmtp_port = dovecot_endpoint
    deliver_message(
        build_eml(sender=b_sender, recipient=b_email, subject=b_subject,
                  message_id=f"<isolation-{tag}@example.com>"),
        host, lmtp_port, sender=b_sender, recipient=b_email,
    )
    a_account_id = _add_mail_account(app_client, a_token, a_email)
    b_account_id = _add_mail_account(app_client, b_token, b_email)

    def _b_inbox() -> str | None:
        folders = app_client.get(f"/api/accounts/{b_account_id}/folders", headers=_as(b_token))
        return next((f["id"] for f in folders.json() if f["imap_name"] == "INBOX"), None)

    folder_id = _poll(_b_inbox, "B's INBOX being discovered")

    def _b_message() -> str | None:
        listing = app_client.get(
            f"/api/accounts/{b_account_id}/messages", headers=_as(b_token),
            params={"folder_id": folder_id},
        )
        return next(
            (m["id"] for m in listing.json()["messages"] if m["subject"] == b_subject), None,
        )

    message_id = _poll(_b_message, "B's message being synced")

    radicale_host, radicale_port = radicale_endpoint
    b_dav_user = f"iso-b-{tag}"
    b_contact_name, b_contact_email = f"B contact {tag}", f"b-contact-{tag}@example.com"
    with httpx.Client(auth=(b_dav_user, "unused"), timeout=10.0) as remote:
        principal = discover(remote, f"http://{radicale_host}:{radicale_port}/")
        calendar_url = create_calendar(remote, principal, "b", f"B cal {tag}")
        put_object(remote, f"{calendar_url}isolation-{tag}.ics",
                   sample_event(f"isolation-{tag}", b_subject), "text/calendar; charset=utf-8")
        book_url = create_addressbook(remote, principal, "b-book", f"B book {tag}")
        # A category and an embedded photo, so the groups index, the photo
        # index and the photo route each have something of B's to leak.
        card = sample_contact(f"isolation-{tag}", b_contact_name, b_contact_email).replace(
            "END:VCARD",
            f"CATEGORIES:B group {tag}\r\nPHOTO;ENCODING=b;TYPE=PNG:{_PIXEL}\r\nEND:VCARD",
        )
        put_object(remote, f"{book_url}isolation-{tag}.vcf", card, "text/vcard; charset=utf-8")
    a_dav_account_id = _add_dav_account(app_client, a_token, f"iso-a-{tag}")
    b_dav_account_id = _add_dav_account(app_client, b_token, b_dav_user)

    def _b_dav() -> dict[str, str] | None:
        found = asyncio.run(_mirrored_dav(postgres_url, b_dav_account_id))
        return found if len(found) == 4 else None

    dav = stack.wait_for(_b_dav, description="B's event and contact mirrored", timeout_s=90)

    rows: dict[str, Any] = {
        "tag": tag, "b_user_id": b_user_id, "account_id": b_account_id,
        "folder_id": folder_id, "message_id": message_id, "subject": b_subject,
        "email": b_email, "sender": b_sender, "view_id": str(uuid.uuid4()),
        "alert_id": str(uuid.uuid4()), "order_id": str(uuid.uuid4()),
        "subscription_id": str(uuid.uuid4()), "identity_id": str(uuid.uuid4()),
        "verdict_id": str(uuid.uuid4()), "run_id": str(uuid.uuid4()),
        "exception_id": str(uuid.uuid4()), "pending_send_id": str(uuid.uuid4()),
        "pending_attachment_id": str(uuid.uuid4()),
        "outbox_id": str(uuid.uuid4()), "outbox_attachment_id": str(uuid.uuid4()),
        "assistant_chat_id": str(uuid.uuid4()), "assistant_item_id": str(uuid.uuid4()),
        "assistant_attachment_id": str(uuid.uuid4()),
    }
    asyncio.run(_seed_owned_rows(postgres_url, b_person, rows))

    b = {
        "account_id": b_account_id, "dav_account_id": b_dav_account_id,
        "folder_id": folder_id, "message_id": message_id, **dav,
        "contact_email": b_contact_email,
        "sign_in_id": app_client.get("/api/me/sign-ins", headers=_as(b_token)).json()[0]["id"],
        **{key: rows[key] for key in (
            "view_id", "alert_id", "order_id", "subscription_id", "identity_id",
            "pipeline_revision", "verdict_id", "run_id", "exception_id", "pending_send_id",
            "pending_attachment_id", "outbox_id", "outbox_attachment_id", "notification_id",
            "assistant_chat_id", "assistant_item_id", "assistant_attachment_id",
        )},
    }
    return World(
        owner_token=owner_token, a_token=a_token, b_token=b_token,
        a_user_id=a_user_id, b_user_id=b_user_id,
        a_account_id=a_account_id, b_account_id=b_account_id,
        a_dav_account_id=a_dav_account_id, b_dav_account_id=b_dav_account_id,
        b=b,
        b_markers=frozenset({
            b_user_id, b_email, b_subject, b_sender, f"B cal {tag}", f"B view {tag}",
            f"Merchant {tag}", f"B book {tag}", f"B group {tag}", b_contact_name,
            f"Reasoning {tag}", f"Run stage {tag}", f"Notification {tag}", f"Staged {tag}",
            f"images-{tag}@example.com", f"staged-{tag}.txt",
            f"Given up {tag}", f"given-up-{tag}.txt",
            f"B chat {tag}",
            # A bare counter and a revision number would match anything.
            *(
                value for key, value in b.items()
                if key not in ("pipeline_revision", "notification_id")
            ),
        }),
        b_content=frozenset({b_subject, b_sender}),
        stack=stack,
        a_subject=a_person.subject,
        b_subject=b_person.subject,
    )


def _leaked(body: str, markers: frozenset[str]) -> list[str]:
    return sorted(marker for marker in markers if marker in body)


@pytest.mark.parametrize("case", route_cases(), ids=lambda case: case.route)
def test_route(app_client: httpx.Client, world: World, case: RouteCase) -> None:
    method, path = fill_path(case.route, case.params(world) if case.params else {})
    kwargs: dict[str, Any] = {"follow_redirects": False}
    if case.query:
        kwargs["params"] = case.query(world)
    if case.body:
        kwargs["json"] = case.body(world)
    if case.files:
        kwargs["files"] = case.files(world)

    def call(headers: dict[str, str]) -> Any:
        return app_client.request(method, path, headers=headers, **kwargs)

    if case.kind == "public":
        response = call(_NO_TOKEN)
        assert response.status_code != 401, response.text
    elif case.kind == "own":
        response = call(_as(world.a_token))
        assert 200 <= response.status_code < 300 or response.status_code in case.also, (
            response.text
        )
        assert not _leaked(response.text, world.b_markers)
        if case.after:
            case.after(world)
    elif case.kind == "stream":
        assert call(_NO_TOKEN).status_code == 401
    elif case.kind in ("account_path", "resource_id"):
        response = call(_as(world.a_token))
        assert response.status_code in (403, 404), response.text
    else:
        refused = call(_as(world.a_token))
        assert refused.status_code == 403, refused.text
        allowed = call(_as(world.owner_token))
        assert (
            200 <= allowed.status_code < 300 or allowed.status_code in case.owner_also
        ), allowed.text
        assert not _leaked(allowed.text, world.b_content)


def test_tools(app_client: httpx.Client, world: World) -> None:
    """Every classified MCP tool, called as A."""
    session = McpHttpSession(app_client, "/mcp/", _as(world.a_token))
    for case in tool_cases():
        message = session.call_tool(case.tool, case.arguments(world), _as(world.a_token))
        if case.kind == "own":
            assert "error" not in message and not message["result"].get("isError"), message
        leaked = _leaked(json.dumps(message), world.b_markers)
        assert not leaked, f"{case.tool} returned B's data to A: {leaked}"


@pytest.mark.parametrize("check", checks(), ids=lambda check: check.__name__.strip("_"))
def test_check(app_client: httpx.Client, world: World, check: Check) -> None:
    """Every free-form check an area module adds."""
    check(app_client, world)


def test_the_world_holds_what_it_claims(app_client: httpx.Client, world: World) -> None:
    """B's data really carries B's markers -- otherwise every "nothing of
    B's appears" assertion above would pass on an empty world."""
    listing = app_client.get(
        f"/api/accounts/{world.b_account_id}/messages", headers=_as(world.b_token),
        params={"folder_id": world.b["folder_id"]},
    )

    assert listing.status_code == 200
    assert world.b_content <= set(_leaked(listing.text, world.b_markers))

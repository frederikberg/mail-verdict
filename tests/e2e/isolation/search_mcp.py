"""Text and semantic search, unified views, and every assistant (MCP) tool:
they see the caller's own accounts and views, and nothing of anyone else's."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from typing import Any

import httpx
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import create_async_engine

from mail_verdict.database.models import Message, MessageEmbedding
from mail_verdict.embeddings.provider import EMBEDDING_DIMENSIONS
from mail_verdict.embeddings.vectors import pack
from tests.e2e.isolation import RouteCase, ToolCase, World
from tests.helpers.mcp_http import McpHttpSession
from tests.setup.auth import bearer


def _subject(world: World) -> str:
    """The subject of B's message."""
    return next(content for content in world.b_content if "@" not in content)


def _word(world: World) -> str:
    """A word of B's subject: it finds B's message, and echoed back in a
    response it is not one of B's markers."""
    return _subject(world).split()[0]


def _view_name(world: World) -> str:
    """The name of B's unified view."""
    return next(marker for marker in world.b_markers if marker.startswith("B view "))


def _account(world: World) -> dict[str, str]:
    return {"account_id": world.b_account_id}


def _view(world: World) -> dict[str, str]:
    return {"view_id": world.b["view_id"]}


def _mail(world: World) -> dict[str, Any]:
    return {"mail_id": world.b["message_id"]}


def _on_b_account(world: World) -> dict[str, Any]:
    return {
        "account_id": world.b_account_id, "to": ["planted@example.com"],
        "subject": "Planted by A", "body_text": "planted",
    }


ROUTE_CASES: list[RouteCase] = [
    # api/search.py
    RouteCase("POST /api/search", "own", body=lambda world: {"q": _word(world)}),
    # api/embeddings.py -- the stack has no embedding provider, so the query
    # cannot be embedded; the check below searches with a stub for one.
    RouteCase(
        "POST /api/embeddings/search", "own", body=lambda world: {"q": _word(world)},
        also=(503,),
    ),
    # api/unified.py
    RouteCase(
        "PUT /api/accounts/{account_id}/emoji", "account_path", params=_account,
        body=lambda world: {"emoji": "x"},
    ),
    RouteCase("GET /api/unified/folders", "own"),
    RouteCase("GET /api/unified/folder-order", "own"),
    RouteCase("PUT /api/unified/folder-order", "own", body=lambda world: {"order": []}),
    RouteCase(
        "POST /api/unified/views", "own",
        body=lambda world: {"name": f"A view {uuid.uuid4().hex[:8]}"},
    ),
    RouteCase(
        "POST /api/unified/mails", "resource_id",
        body=lambda world: {"folder_name": _view_name(world)},
    ),
    RouteCase(
        "PATCH /api/unified/views/{view_id}", "resource_id", params=_view,
        body=lambda world: {"name": "Taken by A"},
    ),
    RouteCase("DELETE /api/unified/views/{view_id}", "resource_id", params=_view),
]

TOOL_CASES: list[ToolCase] = [
    ToolCase("list_accounts", "own"),
    ToolCase("get_stats", "own"),
    ToolCase("get_semantic_status", "own"),
    ToolCase("search_mail", "own", arguments=lambda world: {"query": _word(world)}),
    ToolCase(
        "semantic_search_mail", "resource_id",
        arguments=lambda world: {"query": _word(world), "account_id": world.b_account_id},
    ),
    ToolCase("get_mail", "resource_id", arguments=_mail),
    ToolCase("get_thread", "resource_id", arguments=_mail),
    ToolCase("get_verdict", "resource_id", arguments=_mail),
    ToolCase(
        "list_mails", "resource_id", arguments=lambda world: {"account_id": world.b_account_id},
    ),
    ToolCase(
        "list_folders", "resource_id", arguments=lambda world: {"account_id": world.b_account_id},
    ),
    ToolCase(
        "mark_mail", "resource_id", arguments=lambda world: {**_mail(world), "is_seen": True},
    ),
    ToolCase(
        "tag_mail", "resource_id",
        arguments=lambda world: {**_mail(world), "tag_name": "planted"},
    ),
    ToolCase(
        "move_mail", "resource_id",
        arguments=lambda world: {**_mail(world), "target_folder": "INBOX"},
    ),
    ToolCase(
        "submit_spam_feedback", "resource_id",
        arguments=lambda world: {**_mail(world), "account_id": world.b_account_id, "is_spam": True},
    ),
    ToolCase("send_mail", "resource_id", arguments=_on_b_account),
    ToolCase("draft_mail", "resource_id", arguments=_on_b_account),
    ToolCase(
        "reply_mail", "resource_id",
        arguments=lambda world: {**_mail(world), "mode": "reply", "body_text": "planted"},
    ),
]


_VECTOR = [1.0] + [0.0] * (EMBEDDING_DIMENSIONS - 1)


async def _embed_b_message(world: World, model: str) -> None:
    """A vector for B's message under `model`, as the embedding queue leaves it."""
    person = world.stack.person(world.b_subject)
    engine = create_async_engine(world.stack.database_url)
    try:
        with person.unsealed():
            async with engine.begin() as connection:
                msg_key = await connection.scalar(
                    select(Message.msg_key).where(Message.id == uuid.UUID(world.b["message_id"]))
                )
                await connection.execute(insert(MessageEmbedding).values(
                    user_id=person.user_id, account_id=uuid.UUID(world.b_account_id),
                    msg_key=msg_key, message_id=uuid.UUID(world.b["message_id"]), model=model,
                    status="done", dimensions=EMBEDDING_DIMENSIONS,
                    embedding=pack(_VECTOR),
                ))
    finally:
        await engine.dispose()


@contextmanager
def _one_vector_for_everything() -> Iterator[str]:
    """An OpenAI-compatible embeddings endpoint that answers `_VECTOR`: its base url."""
    class Answer(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            asked = json.loads(self.rfile.read(int(self.headers["content-length"])))
            texts = asked["input"] if isinstance(asked["input"], list) else [asked["input"]]
            body = json.dumps({
                "object": "list", "model": asked["model"],
                "data": [
                    {"object": "embedding", "index": i, "embedding": _VECTOR}
                    for i, _ in enumerate(texts)
                ],
                "usage": {"prompt_tokens": 1, "total_tokens": 1},
            }).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, log_format: str, *args: Any) -> None:
            """Say nothing."""

    server = ThreadingHTTPServer(("127.0.0.1", 0), Answer)
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1"
    finally:
        server.shutdown()


def semantic_search_finds_only_the_callers_mail(client: httpx.Client, world: World) -> None:
    """B's message is found by B's meaning search -- over REST and as a tool
    -- and never by A's, whatever account A names."""
    model = f"isolation-{uuid.uuid4().hex[:8]}"
    asyncio.run(_embed_b_message(world, model))

    mine, theirs = bearer(world.a_token), bearer(world.b_token)
    with _one_vector_for_everything() as base_url:
        chosen = client.put("/api/settings/semantic", headers=bearer(world.owner_token), json={
            "data": {
                "provider": "custom", "base_url": base_url, "model": model,
                "custom_api_key": "of-the-stub",
            },
        })
        assert chosen.status_code == 200, chosen.text

        for person in (mine, theirs):
            agreed = client.put("/api/me/ai-providers", headers=person, json={
                "answers": {base_url.removesuffix("/v1"): True},
            })
            assert agreed.status_code == 200, agreed.text

        def b_finds_it() -> bool:
            """B's search moves to the new model once their mail is ready for it."""
            answer = client.post("/api/embeddings/search", headers=theirs, json={"q": "anything"})
            return world.b["message_id"] in answer.text

        world.stack.wait_for(b_finds_it, description="B's search on the new model", timeout_s=120)
        for headers, sees in ((theirs, True), (mine, False)):
            for params in ({}, {"account_id": world.b_account_id}):
                response = client.post(
                    "/api/embeddings/search", headers=headers, json={"q": "anything", **params},
                )
                assert response.status_code == 200, response.text
                assert (world.b["message_id"] in response.text) is sees, response.text

        for headers, sees in ((theirs, True), (mine, False)):
            session = McpHttpSession(client, "/mcp/", headers)
            found = session.call_tool(
                "semantic_search_mail", {"query": "anything"}, headers,
            )
            assert (world.b["message_id"] in json.dumps(found)) is sees, found
            named = session.call_tool(
                "semantic_search_mail",
                {"query": "anything", "account_id": world.b_account_id}, headers,
            )
            assert (world.b["message_id"] in json.dumps(named)) is sees, named


def text_search_finds_only_the_callers_mail(client: httpx.Client, world: World) -> None:
    """B finds their own message by its subject, A finds nothing -- naming
    B's account, folder or message as the cursor changes nothing."""
    subject = _subject(world)
    mine, theirs = bearer(world.a_token), bearer(world.b_token)

    found = client.post("/api/search", headers=theirs, json={"q": subject})
    assert [r["id"] for r in found.json()["results"]] == [world.b["message_id"]]

    for params in (
        {"q": subject},
        {"q": subject, "account_id": world.b_account_id},
        {"q": subject, "folder_ids": [world.b["folder_id"]]},
    ):
        response = client.post("/api/search", headers=mine, json=params)
        assert response.status_code == 200, response.text
        assert response.json()["results"] == [], params
    cursor = client.post(
        "/api/search", headers=mine, json={"q": subject, "before": world.b["message_id"]},
    )
    assert cursor.status_code == 400, cursor.text

    session = McpHttpSession(client, "/mcp/", theirs)
    assert world.b["message_id"] in json.dumps(
        session.call_tool("search_mail", {"query": subject}, theirs)
    )


def b_view_stays_with_b(client: httpx.Client, world: World) -> None:
    """B's view lists B's mail for B, and is neither visible nor writable for
    A -- including A putting their own folders into it or B's into theirs."""
    mine, theirs = bearer(world.a_token), bearer(world.b_token)
    name = _view_name(world)

    listed = client.post("/api/unified/mails", headers=theirs, json={"folder_name": name})
    assert listed.status_code == 200, listed.text
    assert world.b["message_id"] in {m["id"] for m in listed.json()["messages"]}, (
        listed.text, client.get("/api/unified/folders", headers=theirs).text,
    )
    assert name not in client.get("/api/unified/folders", headers=mine).text

    # A cannot put B's folder into A's own view, or into B's.
    created = client.post("/api/unified/views", headers=mine, json={"name": f"Mine {name}"})
    assert created.status_code == 201, created.text
    for view_id in (created.json()["id"], world.b["view_id"]):
        response = client.patch(
            f"/api/folders/{world.b['folder_id']}/prefs", headers=mine,
            json={"unified_view_ids": [view_id]},
        )
        assert response.status_code in (403, 404), response.text


CHECKS = [
    semantic_search_finds_only_the_callers_mail,
    text_search_finds_only_the_callers_mail,
    b_view_stays_with_b,
]

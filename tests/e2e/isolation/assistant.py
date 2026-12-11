"""The assistant: a chat, its items, secrets and attachments and a user's
notes belong to one user, and no one else's calls reach them. The routes
answer 501 after their access check until their work is written, which is
what `also` and `owner_also` allow for."""

from __future__ import annotations

import uuid
from collections.abc import Callable

from tests.e2e.isolation import RouteCase, World

_STUB = (501,)


def _ids(*names: str) -> Callable[[World], dict[str, str]]:
    """Fresh ids for the path: none is the caller's, so the answer can only
    be "not found"."""

    def build(world: World) -> dict[str, str]:
        return {name: str(uuid.uuid4()) for name in names}

    return build


def _secret(world: World) -> dict[str, str]:
    return {"chat_id": str(uuid.uuid4()), "name": "password"}


ROUTE_CASES: list[RouteCase] = [
    RouteCase("GET /api/assistant", "own", also=_STUB),
    RouteCase("GET /api/assistant/chats", "own", also=_STUB),
    RouteCase("POST /api/assistant/chats", "own", body=lambda world: {}, also=_STUB),
    RouteCase("GET /api/assistant/notes", "own", also=_STUB),
    RouteCase("PUT /api/assistant/notes", "own", body=lambda world: {"body": ""}, also=_STUB),
    RouteCase("GET /api/assistant/chats/{chat_id}", "resource_id", params=_ids("chat_id")),
    RouteCase(
        "PATCH /api/assistant/chats/{chat_id}", "resource_id", params=_ids("chat_id"),
        body=lambda world: {"title": "x"},
    ),
    RouteCase("DELETE /api/assistant/chats/{chat_id}", "resource_id", params=_ids("chat_id")),
    RouteCase("GET /api/assistant/chats/{chat_id}/items", "resource_id", params=_ids("chat_id")),
    RouteCase(
        "POST /api/assistant/chats/{chat_id}/messages", "resource_id", params=_ids("chat_id"),
        body=lambda world: {"text": "x"},
    ),
    RouteCase("POST /api/assistant/chats/{chat_id}/stop", "resource_id", params=_ids("chat_id")),
    RouteCase(
        "POST /api/assistant/chats/{chat_id}/compact", "resource_id", params=_ids("chat_id"),
    ),
    RouteCase(
        "POST /api/assistant/chats/{chat_id}/items/{item_id}/answer", "resource_id",
        params=_ids("chat_id", "item_id"), body=lambda world: {"decision": "approve"},
    ),
    RouteCase(
        "POST /api/assistant/chats/{chat_id}/items/{item_id}/undo", "resource_id",
        params=_ids("chat_id", "item_id"), body=lambda world: {},
    ),
    RouteCase(
        "GET /api/assistant/chats/{chat_id}/items/{item_id}/details", "resource_id",
        params=_ids("chat_id", "item_id"),
    ),
    RouteCase(
        "POST /api/assistant/chats/{chat_id}/attachments", "resource_id",
        params=_ids("chat_id"),
        files=lambda world: {"file": ("note.png", b"\x89PNG", "image/png")},
    ),
    RouteCase(
        "GET /api/assistant/chats/{chat_id}/attachments/{attachment_id}", "resource_id",
        params=_ids("chat_id", "attachment_id"),
    ),
    RouteCase(
        "GET /api/assistant/chats/{chat_id}/secrets", "resource_id", params=_ids("chat_id"),
    ),
    RouteCase(
        "PUT /api/assistant/chats/{chat_id}/secrets/{name}", "resource_id", params=_secret,
        body=lambda world: {"value": "isolation"},
    ),
    RouteCase(
        "DELETE /api/assistant/chats/{chat_id}/secrets/{name}", "resource_id", params=_secret,
    ),
    RouteCase("GET /api/admin/assistant/users", "admin", owner_also=_STUB),
    RouteCase(
        "PATCH /api/admin/assistant/users/{user_id}", "admin",
        params=lambda world: {"user_id": world.b_user_id},
        body=lambda world: {"enabled": True}, owner_also=_STUB,
    ),
]

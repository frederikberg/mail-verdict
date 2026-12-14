"""The assistant: a chat, its items, secrets and attachments and a user's
notes belong to one user, and no one else's calls reach them. Every path
names B's own chat (with an item and an attachment of it), so a 404 means
the route refused A, not that the chat was missing."""

from __future__ import annotations

from collections.abc import Callable

from tests.e2e.isolation import RouteCase, World


def _b(*names: str) -> Callable[[World], dict[str, str]]:
    """B's chat (and an item or attachment of it) for the path."""
    keys = {"chat_id": "assistant_chat_id", "item_id": "assistant_item_id",
            "attachment_id": "assistant_attachment_id"}

    def build(world: World) -> dict[str, str]:
        return {name: world.b[keys[name]] for name in names}

    return build


def _secret(world: World) -> dict[str, str]:
    return {"chat_id": world.b["assistant_chat_id"], "name": "password"}


ROUTE_CASES: list[RouteCase] = [
    RouteCase("GET /api/assistant", "own"),
    RouteCase("GET /api/assistant/chats", "own"),
    RouteCase("POST /api/assistant/chats", "own", body=lambda world: {}),
    RouteCase("GET /api/assistant/notes", "own"),
    RouteCase("PUT /api/assistant/notes", "own", body=lambda world: {"body": ""}),
    RouteCase("GET /api/assistant/chats/{chat_id}", "resource_id", params=_b("chat_id")),
    RouteCase(
        "PATCH /api/assistant/chats/{chat_id}", "resource_id", params=_b("chat_id"),
        body=lambda world: {"title": "x"},
    ),
    RouteCase("DELETE /api/assistant/chats/{chat_id}", "resource_id", params=_b("chat_id")),
    RouteCase("GET /api/assistant/chats/{chat_id}/items", "resource_id", params=_b("chat_id")),
    RouteCase(
        "POST /api/assistant/chats/{chat_id}/messages", "resource_id", params=_b("chat_id"),
        body=lambda world: {"text": "x"},
    ),
    RouteCase("POST /api/assistant/chats/{chat_id}/stop", "resource_id", params=_b("chat_id")),
    RouteCase(
        "POST /api/assistant/chats/{chat_id}/compact", "resource_id", params=_b("chat_id"),
    ),
    RouteCase(
        "POST /api/assistant/chats/{chat_id}/items/{item_id}/answer", "resource_id",
        params=_b("chat_id", "item_id"), body=lambda world: {"decision": "approve"},
    ),
    RouteCase(
        "POST /api/assistant/chats/{chat_id}/items/{item_id}/undo", "resource_id",
        params=_b("chat_id", "item_id"), body=lambda world: {},
    ),
    RouteCase(
        "GET /api/assistant/chats/{chat_id}/items/{item_id}/details", "resource_id",
        params=_b("chat_id", "item_id"),
    ),
    RouteCase(
        "POST /api/assistant/chats/{chat_id}/attachments", "resource_id",
        params=_b("chat_id"),
        files=lambda world: {"file": ("note.png", b"\x89PNG", "image/png")},
    ),
    RouteCase(
        "GET /api/assistant/chats/{chat_id}/attachments/{attachment_id}", "resource_id",
        params=_b("chat_id", "attachment_id"),
    ),
    RouteCase(
        "GET /api/assistant/chats/{chat_id}/secrets", "resource_id", params=_b("chat_id"),
    ),
    RouteCase(
        "PUT /api/assistant/chats/{chat_id}/secrets/{name}", "resource_id", params=_secret,
        body=lambda world: {"value": "isolation"},
    ),
    RouteCase(
        "DELETE /api/assistant/chats/{chat_id}/secrets/{name}", "resource_id", params=_secret,
    ),
    # A's own key only ever reaches A's own user row. An empty key is refused
    # before Anthropic is asked, so the case needs no network.
    RouteCase(
        "PUT /api/me/assistant-key", "own", body=lambda world: {"key": ""}, also=(422,),
    ),
    RouteCase("DELETE /api/me/assistant-key", "own"),
    RouteCase("GET /api/admin/assistant/users", "admin"),
    RouteCase(
        "PATCH /api/admin/assistant/users/{user_id}", "admin",
        params=lambda world: {"user_id": world.b_user_id},
        body=lambda world: {"enabled": True},
    ),
]

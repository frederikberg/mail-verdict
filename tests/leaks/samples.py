"""
What a route or tool needs that its description does not say, by
`<METHOD> <route> <field>` or `tool <name> <field>`; `<METHOD> <route>` adds
fields to the smallest body the route describes.

A call refused for its form runs nothing, so the gate fails until it has what
it needs here.
"""

from __future__ import annotations

import base64
import os
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

# Given the ids of the planted rows and a new mark.
Sample = Callable[[Mapping[str, Any], str], Any]

_START = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=1)


def _word(word: str) -> Sample:
    return lambda _ids, _mark: word


SAMPLES: dict[str, Sample] = {
    # Either a month or the days, never both.
    "GET /api/calendar/events month": _word(f"{_START:%Y-%m}"),
    "GET /api/calendar/events start": lambda _ids, _mark: None,
    "GET /api/calendar/events end": lambda _ids, _mark: None,
    "GET /api/calendar/events calendars": lambda ids, _mark: str(ids["dav_collections"]),
    "POST /api/calendar/events/search": lambda _ids, mark: {"q": mark},
    "tool semantic_search_mail received_after": _word("2026-01-01"),
    "tool semantic_search_mail received_before": _word(_START.isoformat()),
    "GET /api/settings/{category} category": _word("calendar"),
    "PUT /api/settings/{category} category": _word("calendar"),
    "GET /api/queues/{name} name": _word("pipeline"),
    "PATCH /api/queues/{name} name": _word("pipeline"),
    "POST /api/accounts/{account_id}/messages/bulk-action": lambda ids, _mark: {
        "ids": [str(ids["messages"])],
    },
    "PUT /api/settings/{category} data": lambda _ids, mark: {"default_calendar_id": mark},
    "POST /api/settings/import data": lambda _ids, mark: {
        "calendar": {"default_calendar_id": mark},
    },
    "POST /api/calendar/invitations/set-aside items": lambda ids, _mark: [
        f"event:{ids['dav_objects']}",
    ],
    "POST /api/alerts/subscriptions/native content_key": lambda _ids, _mark: (
        base64.b64encode(os.urandom(32)).decode()
    ),
    "PUT /api/me/ai-providers answers": lambda _ids, mark: {"api.openai.com": True, mark: True},
    "POST /api/admin/ai-providers/preview changes": lambda _ids, _mark: {
        "ai": {"provider": "custom", "base_url": "https://ai.example.org/v1"},
    },
    "POST /api/unlock/approvals/{approval_id}/approve digits": _word("47"),
    "tool create_event dtstart": _word(_START.isoformat()),
    "tool create_event dtend": _word((_START + timedelta(hours=1)).isoformat()),
    "tool create_event tz": _word("Europe/Berlin"),
    "tool respond_to_event partstat": _word("accepted"),
}

# The same for a field wherever it occurs, by its name alone.
BY_NAME: dict[str, Sample] = {
    "copy": lambda _ids, _mark: os.urandom(8).hex(),
    "birthday": _word("1990-05-04"),
    "photo_data_url": lambda _ids, mark: (
        f"data:image/png;base64,{base64.b64encode(mark.encode()).decode()}"
    ),
    # The start of a list; a position in one is made by the server.
    "cursor": lambda _ids, _mark: None,
    "recurrence_id": _word("20260915T060000Z"),
    "tz": _word("Europe/Berlin"),
}

# Fields whose text is nobody's content, so no mark goes there: a word of the
# server's own that a list is filtered by, or what an administrator writes
# about an account. Whatever is not here is content and must not be readable.
NOT_CONTENT = frozenset({
    "GET /api/embeddings/status model",
    "GET /api/outbox status",
    "GET /api/runs status",
    "POST /api/webhooks/deliveries status",
    "PATCH /api/admin/users/{user_id} display_name",
    "PATCH /api/admin/users/{user_id}/subjects/{subject} subject",
    "DELETE /api/admin/users/{user_id}/subjects/{subject} subject",
    "POST /api/admin/users display_name",
    "POST /api/admin/users email",
    "POST /api/admin/users subject",
    "POST /api/admin/users/{user_id}/subjects subject",
    "POST /api/alerts/dismiss-all kind",
    "tool list_orders kind",
})

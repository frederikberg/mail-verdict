"""
Nobody's content stands in a web address.

A proxy, a browser's history and every log on the way keep addresses. So what a
person looks for, whom they write to and what they call their things travels in
a request's body. Here every parameter of every address is asked whether it
takes free text; one that does is either listed with what it holds, or belongs
in the body.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

_CONTRACT = Path(__file__).parents[2] / "docs/api-contract/openapi.json"
_CLOSED_FORMATS = {"uuid", "date", "date-time"}
_CONTENT = ("anna@example.com", "Anna", "anna", "tax return 2025")

# Parameters that take any text by their schema and hold none of a person's:
# by name, or by "<METHOD> <path> <name>" where the name alone does not say it.
_HOLDS = {
    "account_id": "an id",
    "appearance": "light or dark",
    "calendars": "ids",
    "category": "a settings category of the server's",
    "copy": "a copy of the key service",
    "filter": "a mark mail is selected by",
    "folder_id": "an id, or the archive's fixed name",
    "kind": "a kind of alert or sign-in of the server's",
    "model": "an embedding model",
    "month": "a month",
    "recurrence_id": "a date",
    "since": "a time and ids, encoded",
    "stage_id": "an id of a pipeline stage",
    "status": "a state of the server's",
    "subject": "the id a sign-in service gives a person or a key",
    "tz": "a time zone",
    "GET /queues/{name} name": "a queue of the server's",
    "PATCH /queues/{name} name": "a queue of the server's",
}

# The name a person gave a webhook or its secret, by which these routes find it.
_NAMES_IN_ADDRESSES = {
    "DELETE /secrets/{name} name",
    "PUT /secrets/{name} name",
    "GET /webhooks/deliveries name",
    "POST /webhooks/{name}/backfill name",
    "POST /webhooks/{name}/retry-failed name",
}


def _takes_free_text(schema: dict[str, Any]) -> bool:
    branches = schema.get("anyOf") or schema.get("oneOf")
    if branches:
        return any(_takes_free_text(branch) for branch in branches)
    if schema.get("type") == "array":
        return _takes_free_text(schema["items"])
    if schema.get("type") != "string" or schema.get("format") in _CLOSED_FORMATS:
        return False
    if "enum" in schema or "const" in schema:
        return False
    return any(re.search(schema.get("pattern", ""), text) for text in _CONTENT)


def test_no_parameter_of_an_address_takes_content() -> None:
    contract = json.loads(_CONTRACT.read_text())
    free = {
        f"{method.upper()} {path} {parameter['name']}"
        for path, operations in contract["paths"].items()
        for method, operation in operations.items()
        for parameter in operation.get("parameters", [])
        if parameter["in"] in ("path", "query") and _takes_free_text(parameter["schema"])
    }
    assert "GET /calendar/events tz" in free, "the walk finds no parameter at all"
    assert free >= _NAMES_IN_ADDRESSES, "one of these is gone: take it off the list"
    unknown = {
        where for where in free - _NAMES_IN_ADDRESSES
        if where not in _HOLDS and where.rsplit(" ", 1)[1] not in _HOLDS
    }
    assert not unknown, (
        "these addresses take any text. Content belongs in the request's body; "
        f"a parameter that holds none is listed with what it holds: {sorted(unknown)}"
    )

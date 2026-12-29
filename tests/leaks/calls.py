"""
Every route and every tool of a running server, called with a mark in every
text it takes. What to send comes from the server's own description of itself
(OpenAPI, `tools/list`), so a new route is called by being there.

The point is what a request leaves behind, not its answer: a refused one and
one that fails say as much about the log as one that works.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import Any

import httpx

from tests.helpers.mcp_http import McpHttpSession
from tests.leaks.marks import Marks
from tests.leaks.samples import BY_NAME, NOT_CONTENT, SAMPLES

# Reading first, and deleting last: there has to be something to read.
READING_AND_WRITING = ("get", "head", "put", "patch", "post")
_ORDER = (*READING_AND_WRITING, "delete")
# These end what every other call needs; the gate calls them last, by name.
ENDING = ("/unlock/sign-out", "/unlock/start-over")
# Starlette keeps an upload in memory up to 1 MB and in a file above.
_UPLOAD_BYTES = 1_500_000
_DEEPEST = 6
_REFUSED = (400, 404, 409, 413, 415, 422)


_ALIASES = {
    "calendars": "dav_collections",
    "events": "dav_objects", "mails": "messages", "objects": "dav_objects",
    "runs": "pipeline_runs",
}

# What each call was answered, by its name: the HTTP status, and for a tool the
# status that would mean the same.
Answers = dict[str, int]


class Caller:
    """Calls a server as one person."""

    def __init__(
        self, url: str, headers: Callable[[], dict[str, str]], marks: Marks, ids: Mapping[str, Any],
    ) -> None:
        """
        Args:
            url: The server
            headers: Makes the headers of a request, its token among them
            marks: The run's marks
            ids: The id of one row of each table, for parameters naming one
        """
        self._headers, self._marks, self._ids = headers, marks, ids
        self._http = httpx.Client(
            base_url=url, timeout=30,
            # The server ends a connection a request failed on.
            limits=httpx.Limits(max_keepalive_connections=0),
        )
        self._schemas: dict[str, Any] = {}
        self._described: dict[str, Any] | None = None

    def __enter__(self) -> Caller:
        return self

    def __exit__(self, *_exc: object) -> None:
        self._http.close()

    def every_route(self, methods: tuple[str, ...], only: str | None = None) -> Answers:
        """
        Call each route with everything it takes, and once more with only
        what it requires if that was refused.

        Args:
            methods: The HTTP methods to call
            only: Just the one route with this path
        """
        if self._described is None:  # Read once: a locked person cannot.
            self._described = self._http.get(
                "/api/openapi.json", headers=self._headers(),
            ).raise_for_status().json()
        self._schemas = described = self._described
        answers: Answers = {}
        operations = [
            (method, path, item[method])
            for path, item in described["paths"].items() for method in item
            if method in methods and (path == only if only else path not in ENDING)
        ]
        assert operations
        for method, path, operation in sorted(operations, key=lambda o: _ORDER.index(o[0])):
            name = f"{method.upper()} /api{path}"
            status = self._call(name, method, path, operation, optional=True)
            if status in _REFUSED:
                again = self._call(name, method, path, operation, optional=False)
                status = status if again == 422 else again
            answers[name] = status
        return answers

    def every_tool(self, *, deleting: bool) -> Answers:
        """Call each MCP tool the same way: those that delete, or the others."""
        session = McpHttpSession(self._http, "/mcp/", self._headers())  # type: ignore[arg-type]
        tools = session.list_tools(self._headers())["result"]["tools"]
        assert tools
        answers: Answers = {}
        for tool in tools:
            if bool(tool.get("annotations", {}).get("destructiveHint")) != deleting:
                continue
            self._schemas = tool["inputSchema"]
            for optional in (True, False):
                arguments = self._object(tool["inputSchema"], f"tool {tool['name']}", optional)
                answer = session.call_tool(tool["name"], arguments, self._headers())
                said = json.dumps(answer)
                answers[f"tool {tool['name']}"] = (
                    422 if "validation error" in said else 423 if '"locked' in said
                    else 500 if '"isError": true' in said else 200
                )
                if answers[f"tool {tool['name']}"] != 422:
                    break
        return answers

    def mail_with_a_file(self, account_id: uuid.UUID) -> Answers:
        """Send a mail with a large file: this route reads its form by hand,
        so its description does not say that it takes one."""
        where = "POST /api/outbox (form)"
        data = {
            "account_id": str(account_id), "kind": "send", "to": ["somebody@example.com"],
            "subject": self._marks.new(f"{where} subject"),
            "body_text": self._marks.new(f"{where} body_text"),
        }
        answer = self._http.post(
            "/api/outbox", headers=self._headers(), data={"data": json.dumps(data)},
            files={"attachments": self._file(f"{where} attachments")},
        )
        return {where: answer.status_code}

    def _call(
        self, name: str, method: str, path: str, operation: dict[str, Any], *, optional: bool,
    ) -> int:
        query: dict[str, Any] = {}
        for parameter in operation.get("parameters", []):
            where = f"{name} {parameter['name']}"
            if parameter["in"] == "path":
                value = self._value(parameter["schema"], where, parameter["name"], optional, 0)
                path = path.replace(f"{{{parameter['name']}}}", str(value))
            elif parameter["in"] == "query" and (optional or parameter.get("required")):
                query[parameter["name"]] = self._value(
                    parameter["schema"], where, parameter["name"], optional, 0,
                )
        # A sample of None leaves the parameter out.
        query = {key: value for key, value in query.items() if value is not None}
        body: dict[str, Any] = {}
        for kind, content in operation.get("requestBody", {}).get("content", {}).items():
            value = self._value(content["schema"], name, "", optional, 0)
            if kind == "multipart/form-data":
                files = {key: item for key, item in value.items() if isinstance(item, tuple)}
                body = {"files": files, "data": {
                    key: item for key, item in value.items() if key not in files
                }}
            else:
                body = {"json": value}
        with self._http.stream(
            method.upper(), f"/api{path}", params=query, headers=self._headers(), **body,
        ) as answer:
            if "event-stream" in answer.headers.get("content-type", ""):
                return answer.status_code
            # A request without a device session that counts got no further
            # than one without a sign-in.
            return 401 if b'"device_required"' in answer.read() else answer.status_code

    def _file(self, where: str) -> tuple[str, bytes, str]:
        line = f"{self._marks.new(where)}\n".encode()
        return (
            f"{self._marks.new(where + ' file name')}.txt",
            line * (_UPLOAD_BYTES // len(line)), "text/plain",
        )

    def _object(self, schema: dict[str, Any], where: str, optional: bool, depth: int = 0) -> Any:
        required = schema.get("required", [])
        if (sample := SAMPLES.get(where)) is not None:
            optional = False
        added = {} if sample is None else sample(self._ids, self._marks.new(where))
        return added | {
            name: self._value(inner, f"{where} {name}", name, optional, depth + 1)
            for name, inner in schema.get("properties", {}).items()
            if optional or name in required
        }

    def _value(
        self, schema: dict[str, Any], where: str, name: str, optional: bool, depth: int,
    ) -> Any:
        """Something the schema accepts, a mark wherever it takes free text."""
        if name and (sample := SAMPLES.get(where) or BY_NAME.get(name)) is not None:
            return sample(self._ids, self._marks.new(where))
        if "$ref" in schema:
            found: Any = self._schemas
            for part in schema["$ref"].removeprefix("#/").split("/"):
                found = found[part]
            schema = found
        if "const" in schema:
            return schema["const"]
        if "enum" in schema:
            return schema["enum"][0]
        for several in ("anyOf", "oneOf", "allOf"):
            if several in schema:
                choices = [s for s in schema[several] if s.get("type") != "null"]
                return self._value(choices[0], where, name, optional, depth)
        kind = schema.get("type")
        if kind == "object" or "properties" in schema:
            if depth > _DEEPEST:
                return {}
            if "properties" in schema:
                return self._object(schema, where, optional, depth)
            return {self._marks.new(f"{where} (key)"): self._marks.new(where)}
        if kind == "array":
            if depth > _DEEPEST:
                return []
            return [self._value(schema.get("items", {}), where, name, optional, depth + 1)]
        if kind == "boolean":
            return True
        if kind in ("integer", "number"):
            return max(schema.get("minimum", 1), schema.get("exclusiveMinimum", 0) + 1)
        return self._text(schema, where, name)

    def _text(self, schema: dict[str, Any], where: str, name: str) -> Any:
        form = schema.get("format")
        if form == "binary" or schema.get("contentMediaType"):
            return self._file(where)
        if form == "uuid" or (name.endswith("_id") and form is None):
            return str(self._row(name.removesuffix("s")))
        if form in ("date-time", "date", "time"):
            now = datetime.now(timezone.utc)
            return {"date-time": now, "date": now.date(), "time": now.time()}[form].isoformat()
        mark = "word" if where in NOT_CONTENT else self._marks.new(where)
        accepted = [
            text for text in (mark, f"https://{mark}.invalid/{mark}", f"{mark}@example.com")
            if re.search(schema.get("pattern", ""), text)
            and len(text) <= schema.get("maxLength", len(text))
        ]
        if form == "email" or "email" in name or "address" in name:
            accepted.sort(key=lambda text: "@" not in text)
        elif "url" in name or form == "uri":
            accepted.sort(key=lambda text: "://" not in text)
        return accepted[0] if accepted else mark[: schema.get("maxLength", len(mark))]

    def _row(self, name: str) -> Any:
        """The planted row a parameter names. Every ending of the name is tried,
        the longest first, against the ends of the tables' names: `chat_id`
        finds `assistant_chats`, `target_folder_id` finds `folders`."""
        words = name.removesuffix("_id").split("_")
        for first in range(len(words)):
            what = f"{'_'.join(words[first:])}s"
            table = _ALIASES.get(what) or min(
                (t for t in self._ids if t == what or t.endswith(f"_{what}")), key=len, default="",
            )
            if table in self._ids:
                return self._ids[table]
        return uuid.uuid4()

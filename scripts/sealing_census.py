"""
Counts what sealing the content columns costs across the server: every place
that names one, sorted by what has to happen to it.

    python scripts/sealing_census.py [--src SRC] [--indexes DUMP] [--list KIND]

Reads the source, runs nothing. ORM and Core code is read from the syntax
tree, `text()` SQL is parsed with sqlglot (`uv run --with sqlglot`). The kinds:

- plain      selected, inserted or loaded through the ORM: the column type
             does it, nothing to change
- null       tested for NULL only: nothing to change
- equality   ORM equality or in_(): a blind index beside the column, the
             query stays
- compute    ORM code sorting, matching, hashing or calling a function on it:
             rewrite
- raw        text() that only returns or writes it: name the columns
             (opened(), sealed_param()), the SQL stays
- raw_equality  text() comparing it: compare the blind index, by hand
- raw_compute   text() computing on it: rewrite

`msg_key` is counted by itself: it is the Message-ID, but it is only ever an
opaque key, so storing its hash leaves the statements as they are.
"""

from __future__ import annotations

import argparse
import ast
import importlib
import json
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import sqlglot
from sqlglot import exp

_MAIL = (
    "message_id subject from_addr to_addrs cc_addrs bcc_addrs reply_to in_reply_to references "
    "body_text body_html raw_headers raw_source keywords search_vector"
)
_DRAFT = "from_addr to_addrs cc_addrs bcc_addrs subject body_text body_html in_reply_to references"
_FILE = "filename content_type content_id data"

# What a human would recognise, per table. Ids, dates, sizes, flags, states
# and queue bookkeeping are left out; so is what is encrypted already.
CONTENT: dict[str, set[str]] = {table: set(columns.split()) for table, columns in {
    "accounts": "name imap_host imap_user imap_password smtp_host smtp_user smtp_password "
                "state_error",
    "folders": "imap_name display_name sync_error",
    "messages": _MAIL,
    "attachments": _FILE,
    "glacier_messages": _MAIL + " origin_imap_name",
    "glacier_attachments": _FILE,
    "outbox": _DRAFT + " raw_source error sent_message_id",
    "outbox_attachments": _FILE,
    "pending_sends": _DRAFT,
    "pending_send_attachments": _FILE,
    "sync_notifications": "error detail",
    "sync_state": "last_error",
    "folder_prefs": "display_name",
    "identities": "email display_name",
    "image_exceptions": "value",
    "unified_views": "name emoji",
    "mail_tags": "tag_name",
    "verdicts": "message_id_hdr from_addr reasoning",
    "pipeline_runs": "from_addr trace last_error skip_reason",
    "pipeline_revisions": "document note",
    "message_embeddings": "embedding last_error",
    "webhook_deliveries": "name config last_error",
    "correspondents": "address display_name",
    "dav_accounts": "name url username password state_error principal_url calendar_home_url "
                    "addressbook_home_url",
    "dav_collections": "href slug display_name description sync_error",
    "dav_objects": "href data uid summary organizer attendees emails",
    "dav_notifications": "error detail",
    "calendar_intake": "ical_uid reason",
    "alerts": "title body url dedupe_key",
    "orders": "merchant subject summary summary_preview",
    "order_mails": "subject from_addr",
    "order_facts": "label value value_norm carrier",
    "order_documents": "filename text barcodes",
    "order_files": "filename data last_error",
    "order_jobs": "filter_reason decision last_error",
    "assistant_chats": "title starter preview",
    "assistant_items": "fallback_text payload internal",
    "assistant_model_messages": "content",
    "assistant_runs": "pending error",
    "assistant_attachments": "filename data",
    "assistant_notes": "body assistant_body",
    "assistant_secrets": "name used_for",
    "user_settings": "data",
    "push_subscriptions": "label",
    "message_action_submissions": "response",
}.items()}

_KINDS = (
    "plain", "null", "equality", "compute", "raw", "raw_equality", "raw_compute", "msg_key",
)
_NULL_TESTS = {"is_", "is_not", "isnot"}
_EQUALITY = {"in_", "not_in", "is_distinct_from", "is_not_distinct_from"}
_COMPUTING_METHODS = {
    "ilike", "like", "op", "desc", "asc", "contains", "startswith", "endswith", "regexp_match",
    "overlap", "has_key", "any", "concat", "collate", "over", "cosine_distance",
}
_COMPUTING_CALLS = {
    "cast", "tuple_", "case", "desc", "asc", "distinct_on", "order_by", "group_by", "distinct",
    "any_", "all_", "fuzzy_token_predicate", "after_cursor", "before_cursor",
}
_TRANSPARENT_CALLS = {
    "select", "values", "defer", "undefer", "load_only", "label", "returning", "add_columns",
    "with_only_columns", "count", "options", "deferred",
}
# Helpers that take a mapped class as an argument and compute on its columns.
_CLASS_PARAMETERS = {"entity", "msg", "table", "sibling", "model"}


@dataclass(frozen=True)
class Use:
    """One place a content column is named."""

    kind: str
    path: str
    line: int
    column: str
    how: str


def _attribute_name(column: str) -> str:
    return "msg_references" if column == "references" else column


def _classes(src: Path) -> dict[str, str]:
    """Mapped class name -> table name, read from models.py."""
    tree = ast.parse((src / "mail_verdict/database/models.py").read_text())
    found = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            for statement in node.body:
                if (
                    isinstance(statement, ast.Assign)
                    and getattr(statement.targets[0], "id", "") == "__tablename__"
                    and isinstance(statement.value, ast.Constant)
                ):
                    found[node.name] = str(statement.value.value)
    return found


def _orm_uses(tree: ast.Module, path: str, classes: dict[str, str]) -> Iterator[Use]:
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    names = dict(classes)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
            and getattr(node.value.func, "id", "") == "aliased"
            and isinstance(node.targets[0], ast.Name) and node.value.args
            and getattr(node.value.args[0], "id", "") in classes
        ):
            names[node.targets[0].id] = classes[node.value.args[0].id]  # type: ignore[attr-defined]
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute) or not isinstance(node.value, ast.Name):
            continue
        owner = node.value.id
        table = names.get(owner)
        generic = table is None and owner in _CLASS_PARAMETERS
        if generic:
            table = "messages"
        if table is None:
            continue
        column = "references" if node.attr == "msg_references" else node.attr
        if column == "msg_key" and not generic:
            yield Use("msg_key", path, node.lineno, f"{table}.{column}", "")
            continue
        if column not in CONTENT.get(table, ()):
            continue
        kind, how = _orm_kind(node, parents)
        if generic and (kind != "compute" or (how == "[...]" and owner != "model")):
            continue  # a loaded row, not the mapped class
        yield Use(kind, path, node.lineno, f"{table}.{column}", how)


def _orm_kind(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> tuple[str, str]:
    current: ast.AST = node
    while current in parents:
        parent = parents[current]
        if isinstance(parent, ast.Attribute) and parent.value is current:
            method = parent.attr
            if method in _NULL_TESTS:
                return "null", method
            if method in _EQUALITY:
                return "equality", method
            if method in _COMPUTING_METHODS:
                return "compute", method
            if method not in _TRANSPARENT_CALLS:
                return "plain", method
        elif isinstance(parent, ast.Subscript) and parent.value is current:
            return "compute", "[...]"
        elif isinstance(parent, ast.Compare):
            return "equality", type(parent.ops[0]).__name__
        elif isinstance(parent, ast.BinOp):
            return "compute", type(parent.op).__name__
        elif isinstance(parent, ast.Call) and current is not parent.func:
            function = parent.func
            name = getattr(function, "attr", getattr(function, "id", ""))
            on_func = isinstance(function, ast.Attribute) and (
                getattr(function.value, "id", "") == "func"
            )
            if name == "count":
                return "null", name
            if on_func or name in _COMPUTING_CALLS:
                return "compute", name
            if name in _TRANSPARENT_CALLS:
                return "plain", name
        elif isinstance(parent, ast.stmt):
            break
        current = parent
    return "plain", ""


def _sql_texts(tree: ast.Module, module: str) -> Iterator[tuple[int, str]]:
    """Every string handed to text(), with interpolated constants filled in."""
    loaded = None
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call) and node.args
            and getattr(node.func, "id", "") in ("text", "sql_text")
        ):
            continue
        if loaded is None:
            loaded = vars(importlib.import_module(module))
        yield node.lineno, _render(node.args[0], loaded)


def _render(node: ast.AST, constants: dict[str, object]) -> str:
    if isinstance(node, ast.Constant):
        return str(node.value)
    if isinstance(node, ast.Name):
        return str(constants.get(node.id, "placeholder"))
    if isinstance(node, ast.BinOp):
        return _render(node.left, constants) + _render(node.right, constants)
    if isinstance(node, ast.JoinedStr):
        return "".join(
            _render(part.value if isinstance(part, ast.FormattedValue) else part, constants)
            for part in node.values
        )
    return "placeholder"


def _raw_uses(sql: str, path: str, line: int) -> tuple[list[Use], bool]:
    """The content columns one SQL statement names; False if it did not parse
    and was read by name only."""
    try:
        statement = sqlglot.parse_one(sql, dialect="postgres")
    except sqlglot.errors.SqlglotError:
        tables = [t for t in CONTENT if re.search(rf"\b{t}\b", sql)]
        return [
            Use("raw_compute", path, line, f"{table}.{column}", "unparsed")
            for table in tables for column in CONTENT[table]
            if column not in ("data", "name", "error") and re.search(rf"\b{column}\b", sql)
        ], False
    tables = {t.alias_or_name: t.name for t in statement.find_all(exp.Table)}
    uses = []
    for node in statement.find_all(exp.Column, exp.Identifier):
        if isinstance(node, exp.Identifier):
            if not isinstance(node.parent, exp.Schema):
                continue
            owners, kind, how = [node.parent.this.name], "raw", "insert"
        else:
            owners = [tables[node.table]] if node.table in tables else (
                [] if node.table and node.table.lower() != "excluded" else list(tables.values())
            )
            kind, how = _raw_kind(node)
        for owner in dict.fromkeys(owners):
            if node.name in CONTENT.get(owner, ()):
                uses.append(Use(kind, path, line, f"{owner}.{node.name}", how))
                break
            if node.name == "msg_key":
                uses.append(Use("msg_key", path, line, f"{owner}.msg_key", ""))
                break
    return uses, True


def _raw_kind(node: exp.Expression) -> tuple[str, str]:
    child, parent = node, node.parent
    while parent is not None:
        if isinstance(parent, exp.Is):
            return "null", "is"
        if isinstance(parent, exp.Count):
            return "null", "count"
        if isinstance(parent, exp.EQ) and isinstance(parent.parent, (exp.Update, exp.OnConflict)):
            return "raw", "set"
        if isinstance(parent, (exp.EQ, exp.NEQ, exp.In, exp.NullSafeEQ, exp.NullSafeNEQ)):
            return "raw_equality", type(parent).__name__
        if isinstance(parent, exp.OnConflict):
            return "raw_compute", "on conflict"
        if isinstance(parent, (exp.Select, exp.Returning, exp.Subquery, exp.Union)):
            return "raw", "returned"
        if isinstance(parent, (exp.Alias, exp.Paren, exp.Tuple, exp.Schema, exp.Insert)):
            child, parent = parent, parent.parent
            continue
        if isinstance(parent, (exp.Where, exp.And, exp.Or, exp.Not, exp.Update)):
            return "raw", "bare"
        return "raw_compute", type(parent).__name__
    return "raw", type(child).__name__


def census(src: Path) -> tuple[list[Use], int, int]:
    """Every use, the number of text() statements read, and how many of them
    could only be matched by name."""
    sys.path.insert(0, str(src))
    # In the application's own order: some modules only import after others.
    importlib.import_module("mail_verdict.server")
    classes = _classes(src)
    uses: list[Use] = []
    texts = unparsed = 0
    for file in sorted((src / "mail_verdict").rglob("*.py")):
        path = str(file.relative_to(src / "mail_verdict"))
        if path == "database/models.py":
            continue
        tree = ast.parse(file.read_text())
        uses.extend(_orm_uses(tree, path, classes))
        module = "mail_verdict." + path.removesuffix(".py").replace("/", ".")
        for line, sql in _sql_texts(tree, module.removesuffix(".__init__")):
            texts += 1
            found, parsed = _raw_uses(sql, path, line)
            uses.extend(found)
            unparsed += not parsed
    return uses, texts, unparsed


def _by_area(uses: list[Use]) -> None:
    """Places per area and kind. A place is a line of code and a kind: a select
    naming five columns on one line is one."""
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    for path, _line, kind in {(u.path, u.line, u.kind) for u in uses}:
        counts[path.split("/")[0]][kind] += 1
    print("| area | " + " | ".join(_KINDS) + " |")
    print("|---" * (len(_KINDS) + 1) + "|")
    for area in sorted(counts):
        print(f"| {area} | " + " | ".join(str(counts[area][k] or "") for k in _KINDS) + " |")
    total = sum(counts.values(), Counter())
    print("| **all** | " + " | ".join(str(total[k]) for k in _KINDS) + " |")


def _indexes(dump: Path) -> None:
    """Indexes, constraints and generated columns over content columns."""
    for table, kind, definition, columns in json.loads(dump.read_text()):
        content = [c for c in columns if c in CONTENT.get(table, ()) or c == "msg_key"]
        if content:
            print(f"- {table} ({', '.join(content)}) {kind}: {definition}")


def main() -> None:
    """Print the table, or with --list the places of one kind."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--src", type=Path, default=Path("src"))
    parser.add_argument("--list", choices=_KINDS)
    parser.add_argument("--indexes", type=Path, help="JSON dump of the catalogue")
    args = parser.parse_args()
    uses, texts, unparsed = census(args.src.resolve())
    if args.list:
        for use in sorted({u for u in uses if u.kind == args.list}, key=lambda u: (u.path, u.line)):
            print(f"{use.path}:{use.line} {use.column} {use.how}")
        return
    _by_area(uses)
    print(f"\n{texts} text() statements read, {unparsed} of them matched by name only")
    if args.indexes:
        _indexes(args.indexes)


if __name__ == "__main__":
    main()

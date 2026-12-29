"""
Every column is either sealed or says why it is readable.

A column somebody forgets to seal is a leak nobody notices, so the models are
held to the list from three sides: every owned column is classified, the
mirrored PostIMAP tables are what PostIMAP's own list says they are, and
docs/classification.json is what the models say.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from sqlalchemy import Column, MetaData, Table, Text, Uuid

from mail_verdict.database.models import Base
from mail_verdict.seal.classify import classify, owned_tables, readable, unclassified
from mail_verdict.seal.types import BlindIndex, BlindSet, ContentDigest, HashBytes, Sealed

ROOT = Path(__file__).resolve().parents[2]
POSTIMAP = json.loads((ROOT / "src/mail_verdict/postimap/classification.json").read_text())
OWNED = owned_tables(Base, POSTIMAP)
# PostIMAP's tables this server never reads: its queues, its audit log, its own notes.
NOT_MIRRORED = {"sync_queue", "dav_sync_queue", "sync_audit", "folder_replays"}


@pytest.fixture(scope="module")
def exporter() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "export_classification", ROOT / "scripts/export_classification.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_owned_column_is_classified() -> None:
    assert unclassified(Base.metadata, OWNED) == []
    assert all(holds for holds in OWNED.values()), "a table without a docstring"


def test_a_column_without_a_reason_is_reported() -> None:
    metadata = MetaData()
    Table(
        "things", metadata,
        Column("id", Uuid, info=readable("A random id.")),
        Column("subject", Sealed("thing.subject")),
        Column("nickname", Text),
    )
    assert unclassified(metadata, {"things": "Things."}) == ["things.nickname"]


def test_a_reason_is_a_sentence_a_person_can_read() -> None:
    reasons = [
        (f"{table}.{column.name}", classify(column))
        for table in OWNED for column in Base.metadata.tables[table].columns
    ]
    poor = [
        name for name, entry in reasons
        if entry and entry["form"] == "readable"
        and not (len(entry["reason"]) >= 10 and entry["reason"].endswith("."))
    ]
    assert poor == []


def test_one_domain_means_one_kind_of_content_under_one_key() -> None:
    """The domain is part of what is authenticated, and columns sharing one
    hold bytes that may be copied between them."""
    seen: dict[str, set[tuple[str, str]]] = {}
    for table in Base.metadata.tables.values():
        for column in table.columns:
            if isinstance(column.type, Sealed):
                seen.setdefault(column.type.domain, set()).add(
                    (column.type.holds, column.type.keyed_by),
                )
    assert {domain: kinds for domain, kinds in seen.items() if len(kinds) > 1} == {}


def test_what_is_sealed_with_a_persons_key_goes_when_the_person_does() -> None:
    lacking = []
    for name in OWNED:
        table = Base.metadata.tables[name]
        mine = any(getattr(c.type, "keyed_by", None) == "person" for c in table.columns)
        if not mine or name == "users":
            continue
        owner = table.columns.get("user_id")
        keys = list(owner.foreign_keys) if owner is not None else []
        if not (keys and keys[0].column.table.name == "users" and keys[0].ondelete == "CASCADE"):
            lacking.append(name)
    assert lacking == []


@pytest.mark.parametrize(
    ("copy", "original", "renamed"),
    [
        ("glacier_messages", "messages", {}),
        ("glacier_attachments", "attachments", {"message_id": "glacier_message_id"}),
    ],
)
def test_an_archive_table_has_every_column_of_the_table_it_copies(
    copy: str, original: str, renamed: dict[str, str],
) -> None:
    """Archiving copies rows in SQL and lists both tables as one, so a column
    missing or sealed under another domain is a copy that does not open."""
    ours = Base.metadata.tables[copy].columns
    differing = []
    for column in Base.metadata.tables[original].columns:
        twin = ours.get(renamed.get(column.name, column.name))
        same = twin is not None and type(twin.type) is type(column.type) and getattr(
            twin.type, "domain", None,
        ) == getattr(column.type, "domain", None)
        if not same:
            differing.append(column.name)
    assert differing == []


def _mirror_problems(tables: dict[str, Any]) -> list[str]:
    """Where the mirrored PostIMAP models and PostIMAP's list disagree."""
    problems = []
    for name, theirs in tables.items():
        if name in NOT_MIRRORED:
            continue
        if name not in Base.metadata.tables:
            problems.append(f"{name} is not mirrored")
            continue
        ours = {column.name: column for column in Base.metadata.tables[name].columns}
        for column in sorted(set(theirs["columns"]) ^ set(ours)):
            problems.append(f"{name}.{column} is on one side only")
        for column, entry in theirs["columns"].items():
            kind = ours[column].type if column in ours else None
            if kind is None:
                continue
            wanted: tuple[Any, ...]
            if entry["form"] == "sealed":
                wanted = (Sealed, entry["domain"], entry["holds"])
                found = (type(kind), getattr(kind, "domain", None), getattr(kind, "holds", None))
            elif entry["form"] in ("hash", "digest"):
                kinds = (ContentDigest,) if entry["form"] == "digest" else (
                    (BlindSet,) if entry.get("array") else (BlindIndex, HashBytes)
                )
                wanted = (True, entry["domain"])
                found = (type(kind) in kinds, getattr(kind, "domain", None))
            else:
                wanted = (False,)
                found = (isinstance(kind, (Sealed, BlindIndex, BlindSet, HashBytes)),)
            if wanted != found:
                problems.append(f"{name}.{column} is {entry['form']} there and {found} here")
    return problems


def test_the_mirrored_tables_are_what_postimap_says_they_are() -> None:
    assert _mirror_problems(POSTIMAP["tables"]) == []


def test_a_mirrored_column_on_the_wrong_side_is_reported() -> None:
    changed = json.loads(json.dumps(POSTIMAP["tables"]))
    changed["folders"]["columns"]["separator"] = {
        "form": "sealed", "domain": "folder.separator", "holds": "text",
    }
    changed["folders"]["columns"]["nickname"] = {"form": "readable", "reason": "x"}
    assert _mirror_problems(changed) == [
        "folders.nickname is on one side only",
        "folders.separator is sealed there and (<class 'sqlalchemy.sql.sqltypes.String'>, "
        "None, None) here",
    ]


def test_the_exported_list_is_current(exporter: ModuleType) -> None:
    assert (ROOT / "docs/classification.json").read_text() == exporter.render(), (
        "docs/classification.json is stale: python scripts/export_classification.py"
    )

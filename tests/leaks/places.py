"""
Where content could have ended up, and what of it is there.

Each search returns findings: the place, as narrow as it can be named, and the
content that was found there, by where it had been put.
"""

from __future__ import annotations

import json
import re
import tarfile
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any, NamedTuple

import asyncpg
from testcontainers.core.container import DockerContainer

from mail_verdict.database.models import Base
from mail_verdict.postimap.listener import parse_dsn_from_sqlalchemy_url
from mail_verdict.seal.classify import classify
from mail_verdict.seal.codec import is_sealed
from mail_verdict.seal.types import Sealed
from tests.leaks.marks import Marks

# A sentence, so that a constraint for codes, ids or numbers refuses it.
_SENTENCE = "Your parcel is late, sorry!"

# How much of a statement a finding quotes.
_SHOWN = 300

_COLUMNS = """
SELECT c.relname, a.attname, format_type(a.atttypid, NULL) AS type,
       coalesce(nullif(t.typbasetype, 0), t.oid)::regtype::text AS stored
FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid AND c.relkind IN ('r', 'p', 'm')
JOIN pg_type t ON t.oid = a.atttypid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE a.attnum > 0 AND NOT a.attisdropped
  AND n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg_t%'
ORDER BY 1, a.attnum
"""


class Finding(NamedTuple):
    """Readable content: where it is, and what it is."""

    place: str
    content: str


async def in_columns(database_url: str, marks: Marks) -> list[Finding]:
    """Every value of every column of the database."""
    findings: list[Finding] = []
    connection = await asyncpg.connect(parse_dsn_from_sqlalchemy_url(database_url))
    try:
        for table, column, _type, stored in await connection.fetch(_COLUMNS):
            place = f"{table}.{column}"
            modelled = Base.metadata.tables.get(table)
            kind = None if modelled is None or column not in modelled.c else modelled.c[column].type
            read = f'"{column}"' if stored == "bytea" else f'"{column}"::text'
            for (value,) in await connection.fetch(
                f'SELECT {read} FROM "{table}" WHERE "{column}" IS NOT NULL'
            ):
                raw = value if isinstance(value, bytes) else value.encode()
                findings += [
                    Finding(f"column {place} ({form})", marks.put(number))
                    for number, form in marks.find_in_value(raw)
                ]
                if isinstance(kind, Sealed) and not is_sealed(raw):
                    findings.append(Finding(f"column {place}", "a value that is not sealed"))
    finally:
        await connection.close()
    return findings


async def columns_taking_any_text(database_url: str, postimap: dict[str, Any]) -> set[str]:
    """
    The readable columns nothing keeps from holding content, because the
    database takes a sentence there.

    Args:
        database_url: The database
        postimap: PostIMAP's classification
    """
    taking: set[str] = set()
    connection = await asyncpg.connect(parse_dsn_from_sqlalchemy_url(database_url))
    try:
        columns = await connection.fetch(_COLUMNS)
        # Every constraint of the table and nothing else of it.
        for table in sorted({row["relname"] for row in columns}):
            await connection.execute(
                f'CREATE TEMP TABLE "try_{table}" (LIKE "{table}" INCLUDING CONSTRAINTS)'
            )
        for table, column, *_ in columns:
            await connection.execute(
                f'ALTER TABLE "try_{table}" ALTER COLUMN "{column}" DROP NOT NULL'
            )
        for table, column, _type, stored in columns:
            if not _is_readable(table, column, postimap):
                continue
            written = {
                "bytea": "convert_to($1, 'UTF8')", "text[]": "ARRAY[$1]",
                "jsonb": "to_jsonb($1::text)", "json": "to_json($1::text)",
            }.get(stored, f"$1::text::{stored}")
            try:
                await connection.execute(
                    f'INSERT INTO "try_{table}" ("{column}") VALUES ({written})', _SENTENCE,
                )
            except (asyncpg.DataError, asyncpg.IntegrityConstraintViolationError):
                continue
            taking.add(f"{table}.{column}")
    finally:
        await connection.close()
    return taking


def _is_readable(table: str, column: str, postimap: dict[str, Any]) -> bool:
    """Whether a column is stored as it is. One nobody classified is."""
    if (theirs := postimap["tables"].get(table)) is not None:
        entry = theirs["columns"].get(column)
    else:
        modelled = Base.metadata.tables.get(table)
        entry = None if modelled is None or column not in modelled.c else classify(
            modelled.c[column]
        )
    return entry is None or entry["form"] == "readable"


async def in_database_files(
    database_url: str, container: DockerContainer, marks: Marks,
) -> list[Finding]:
    """Everything Postgres has on disk: tables with their deleted rows,
    indexes, the write-ahead log, statistics, temporary files."""
    connection = await asyncpg.connect(parse_dsn_from_sqlalchemy_url(database_url))
    try:
        await connection.execute("CHECKPOINT")
        folder = await connection.fetchval("SHOW data_directory")
        names = dict(await connection.fetch(
            "SELECT pg_relation_filenode(oid)::text, relname::text FROM pg_class "
            "WHERE pg_relation_filenode(oid) IS NOT NULL"
        ))
    finally:
        await connection.close()
    findings = []
    with tempfile.TemporaryFile() as archive:
        chunks, _ = container.get_wrapped_container().get_archive(folder)
        for chunk in chunks:
            archive.write(chunk)
        archive.seek(0)
        with tarfile.open(fileobj=archive) as files:
            searched = 0
            for entry in files:
                if (content := files.extractfile(entry)) is None:
                    continue
                searched += 1
                relation = names.get(re.split(r"[._]", Path(entry.name).name)[0])
                named = f"{entry.name} ({relation})" if relation else entry.name
                findings += [
                    Finding(f"database file {named}", marks.put(number))
                    for number, _, _ in marks.find(content.read())
                ]
    assert searched > 100, f"only {searched} database files were searched"
    return findings


def in_statements(log: bytes, marks: Marks) -> list[Finding]:
    """The database's own log. The gate has every statement written there with
    its parameters, so content the server sent at all is seen: compared with,
    announced, or written where it is deleted again."""
    statements: dict[bytes, str] = {}  # The last one of each connection.
    failed: dict[bytes, list[int | None]] = {}
    findings = []
    connection = b""
    for line in log.splitlines():
        if found := re.match(rb"\S+ \S+ \S+ \[(\d+)\] ", line):
            connection = found[1]
        if found := re.search(rb"(?:execute [^:]*|statement|STATEMENT): (.*)", line):
            statements[connection] = found[1].decode(errors="replace").strip()
        elif line.startswith(b"\t"):
            # A statement of several lines goes on.
            statements[connection] = (
                f"{statements.get(connection, '')} {line.decode(errors='replace').strip()}"
            )[:_SHOWN]
        numbers = [number for number, _, _ in marks.find(line)]
        if b" ERROR: " in line and numbers:
            failed[connection] = numbers  # Its statement comes after it.
            continue
        if b" STATEMENT: " in line:
            numbers += failed.pop(connection, [])
        findings += [
            Finding(f"sent to the database: {statements.get(connection)}", marks.put(number))
            for number in numbers
        ]
    assert statements, "the database logged no statement"
    return findings + [
        Finding("an error in the database's log", marks.put(number))
        for numbers in failed.values() for number in numbers
    ]


def in_log(log: bytes, marks: Marks) -> list[Finding]:
    """A service's own log, line by line."""
    findings = []
    lines = log.splitlines()
    assert lines, "the log is empty"
    for line in lines:
        for number, _, _ in marks.find(line):
            try:
                entry = json.loads(line)
                place = f"log line {entry['logger']} at {entry['at']}"
            except (ValueError, KeyError, TypeError):
                place = "log text that is no line of the log"
            findings.append(Finding(place, marks.put(number)))
    return findings


def in_files(folder: Path, marks: Marks, *, leave_out: Iterable[Path] = ()) -> list[Finding]:
    """Every file of the server's: those in its folder, those it deleted, and
    those it wrote anywhere else (`server_hook/`)."""
    opened: dict[str, str] = {}
    written: set[Path] = set()
    for line in (folder / "kept" / "written.jsonl").read_text().splitlines():
        entry = json.loads(line)
        opened[Path(entry["path"]).name] = entry["by"]
        written.add(Path(entry["path"]))
    assert written, "the server's processes did not load the hook"
    elsewhere = {
        path for path in written
        if path.is_file() and not str(path).startswith(("/dev/", "/proc/", "/sys/"))
    }
    below = {path for path in folder.rglob("*") if path.is_file()}
    findings = []
    for path in sorted((below | elsewhere) - set(leave_out)):
        name = path.name.partition("-")[2] if path.parent == folder / "kept" else path.name
        place = f"file opened by {opened[name]}" if name in opened else f"file {name}"
        found = {*marks.find_in_value(path.read_bytes()), *marks.find_in_value(name.encode())}
        findings += [Finding(place, marks.put(number)) for number, _ in found]
    return findings


def report(findings: Iterable[Finding]) -> str:
    """The findings for whoever has to close them, a place at a time."""
    places: dict[str, set[str]] = {}
    for place, content in findings:
        places.setdefault(place, set()).add(content)
    lines = []
    for place, contents in sorted(places.items()):
        shown = sorted(contents)
        more = f" and {len(shown) - 4} more" if len(shown) > 4 else ""
        lines.append(f"- {place}\n    holds: {', '.join(shown[:4])}{more}")
    return "\n".join(lines)

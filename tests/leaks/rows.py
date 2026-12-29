"""
One row in every table, with a mark in every column that is sealed or keeps a
hash of content. It walks the models, so a new table or column is covered by
being there. A new check constraint the made-up values do not meet fails the
insert, by name: give the column a value in `VALUES`.

What columns there are comes from the database, so that a column of PostIMAP's
the models leave out is filled as well; what they mean, from the models.
"""

from __future__ import annotations

import os
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import (
    ARRAY,
    JSON,
    Boolean,
    Column,
    Connection,
    Date,
    DateTime,
    Enum,
    Float,
    LargeBinary,
    MetaData,
    Numeric,
    Table,
    Time,
    Uuid,
    insert,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import DOMAIN
from sqlalchemy.types import Integer, TypeDecorator

from mail_verdict.auth.principal import OWNER_USER_ID
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Base
from mail_verdict.seal.keys import unsealed
from mail_verdict.seal.types import BlindIndex, BlindSet, HashBytes, Sealed
from tests.helpers.pipeline_pg import insert_user
from tests.helpers.sealed_pg import TEST_KEYS
from tests.leaks.marks import Marks

_NOW = datetime.now(timezone.utc)

# What a column needs that a value of its type and the first word its check
# constraint allows do not give.
VALUES: dict[str, Any] = {
    "account_keys.dav_account_id": None,
    "account_prefs.folder_order": [str(uuid.uuid4())],
    "account_keys.key_id": os.urandom(8),
    "alerts.recurrence_id": "20260915T060000Z",
    "assistant_attachments.content_type": "text/plain",
    "assistant_chats.next_seq": 2,  # Its item is the first.
    "assistant_items.kind": "assistant_text",
    "attachments.content_type": "text/plain",
    "calendar_intake.recurrence_id": "20260915T060000Z",
    "calendar_prefs.color_override": "#3b82f6",
    "calendar_replies.recurrence_id": "20260915T060000Z",
    "dav_collections.color": "#3b82f6",
    "dav_collections.supported_components": ["VEVENT"],
    "dav_objects.status": "CONFIRMED",
    "device_approvals.digits": "42",
    "glacier_attachments.content_type": "text/plain",
    "image_exceptions.exception_type": "sender",
    "openers.kind": "custody",
    "order_documents.content_type": "application/pdf",
    "order_files.content_type": "application/pdf",
    "person_keys.key_id": os.urandom(8),
    "sign_in_probes.dav_result": "ok",
    "sign_in_probes.imap_result": "ok",
    "sign_in_probes.key_id": os.urandom(8),
    "sign_in_probes.smtp_result": "ok",
}
# PostIMAP's own column types, for what the models do not map.
_DOMAINS: dict[str, Any] = {
    "sealed": b"\xa5\x5e" + os.urandom(60), "blind_hash": os.urandom(16),
    "digest": os.urandom(32), "error_class": "timeout",
}

# What the server reads from a sealed value to answer a list at all; every
# other sealed JSON gets a made-up shape, and has to be handled as well.
_SHAPES: dict[str, Any] = {
    "messages.envelope": lambda mark: {
        "subject": mark(), "from": f"{mark()}@example.com", "to": [f"{mark()}@example.com"],
        "cc": [], "bcc": [], "reply_to": None, "snippet": mark(),
    },
    "accounts.connection": lambda mark: {
        "imap": {"host": f"{mark()}.invalid", "port": 993, "user": mark(), "password": mark()},
        "smtp": {"host": f"{mark()}.invalid", "port": 587, "user": mark(), "password": mark()},
    },
    "dav_accounts.connection": lambda mark: {
        "url": f"https://{mark()}.invalid", "username": mark(), "password": mark(),
    },
    "dav_objects.data": lambda mark: "\r\n".join((
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//test//EN", "BEGIN:VEVENT", f"UID:{mark()}",
        f"DTSTAMP:{_NOW:%Y%m%dT%H%M%SZ}", f"DTSTART:{_NOW:%Y%m%dT%H%M%SZ}", "DURATION:PT1H",
        f"SUMMARY:{mark()}", f"LOCATION:{mark()}", f"DESCRIPTION:{mark()}",
        "END:VEVENT", "END:VCALENDAR", "",
    )),
    "messages.keywords": lambda mark: [mark()],
    "messages.references": lambda mark: [f"<{mark()}@example.com>"],
    "provider_agreements.answer": lambda mark: {"address": mark(), "agreed": True},
    "order_facts.content": lambda mark: {"label": mark(), "value": mark(), "carrier": None},
    "dav_objects.envelope": lambda mark: {
        "uid": mark(), "summary": mark(), "tz": "UTC", "organizer": None, "attendees": [],
        "emails": [f"{mark()}@example.com"],
    },
}
_SHAPES |= {
    f"glacier_messages.{column}": _SHAPES[f"messages.{column}"]
    for column in ("envelope", "keywords", "references")
}

_WHEN = {"received_at", "dtstart", "dtend", "expires_at"}


@dataclass
class Rows:
    """What was planted: the id of each table's row, and the sealed columns
    that got a mark."""

    ids: dict[str, Any] = field(default_factory=dict)
    sealed: set[str] = field(default_factory=set)


async def fill_every_table(
    db: DatabaseConnection, marks: Marks, account_id: uuid.UUID, folder_id: uuid.UUID,
    dav_account_id: uuid.UUID,
) -> Rows:
    """
    Plant the marks, as the owner's content.

    Args:
        db: Where
        marks: The run's marks
        account_id: A mail account of the owner's with its keys
        folder_id: A folder of it
        dav_account_id: A calendar account of the owner's with its keys
    """
    rows = Rows({
        "users": OWNER_USER_ID, "accounts": account_id, "folders": folder_id,
        "dav_accounts": dav_account_id, "key_holders": OWNER_USER_ID,
    })
    # Made-up keys, ways in and sign-ins are somebody else's: they would lock
    # the owner, or keep them from being recognised.
    somebody = await insert_user(db)
    TEST_KEYS.vault_of(OWNER_USER_ID)
    async with db.engine.connect() as connection:
        stored, checks = await connection.run_sync(_stored_tables)
    for table in stored.sorted_tables:
        if (modelled := Base.metadata.tables.get(table.name)) is None:
            continue
        for column in modelled.columns:
            if isinstance(column.type, (Sealed, BlindIndex, BlindSet, HashBytes)):
                table.c[column.name].type = column.type
        account = dav_account_id if _is_dav(table) else account_id
        with unsealed(TEST_KEYS.seeding_ring(OWNER_USER_ID), account):
            await _fill(db, table, checks, marks, rows, account, somebody)
    # A route about a user is about this one; the caller has to stay.
    rows.ids["users"] = somebody
    return rows


def _stored_tables(connection: Connection) -> tuple[MetaData, dict[str, str]]:
    """The tables as they are in the database, and each one's check
    constraints in Postgres' own spelling."""
    stored = MetaData()
    stored.reflect(connection)
    checks: dict[str, str] = {}
    for table, check in connection.execute(text(
        "SELECT conrelid::regclass::text, pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE contype = 'c' AND conrelid <> 0"
    )):
        checks[table] = f"{checks.get(table, '')}\n{check}"
    return stored, checks


def _is_dav(table: Table) -> bool:
    return table.name.startswith("dav_") or any(
        key.column.table.name.startswith("dav_") for key in table.foreign_keys
    )


async def _fill(
    db: DatabaseConnection, table: Table, checks: dict[str, str], marks: Marks, rows: Rows,
    account: uuid.UUID, somebody: uuid.UUID,
) -> None:
    allowed = checks.get(table.name, "")
    values = {
        column: _value(column, allowed, marks, rows, account)
        for column in table.columns
        # Counted and generated columns are the database's.
        if column.identity is None and column.computed is None
        and "nextval(" not in str(getattr(column.server_default, "arg", ""))
    }
    holds_keys = {"wrapped", "tag", "sealed"} & {column.name for column in table.columns}
    if (holds_keys or table.name == "user_identities") and "user_id" in table.columns:
        values[table.c.user_id] = somebody
    sealed = {column for column in table.columns if isinstance(column.type, Sealed)}
    async with db.session() as session:
        if table.name in rows.ids:
            key = next(iter(table.primary_key.columns))
            if sealed:
                await session.execute(
                    update(table).where(key == rows.ids[table.name])
                    # A sealed error goes with its readable class.
                    .values({
                        column: value for column, value in values.items()
                        if column in sealed or column.name.endswith("error_class")
                    })
                )
        elif (await session.execute(select(1).select_from(table).limit(1))).first() and not sealed:
            return  # One row by nature, and it is there.
        else:
            made = await session.execute(
                insert(table).values(values).returning(*table.primary_key.columns)
            )
            rows.ids[table.name] = made.one()[0]
    rows.sealed |= {f"{table.name}.{column.name}" for column in sealed}


def _value(
    column: Column[Any], checks: str, marks: Marks, rows: Rows, account: uuid.UUID,
) -> Any:
    name = f"{column.table.name}.{column.name}"
    kind = column.type
    if name in VALUES:
        return VALUES[name]
    if isinstance(kind, Sealed):
        if name in _SHAPES:
            return _SHAPES[name](lambda: marks.new(name))
        mark = marks.new(name)
        if kind.holds == "json":
            return {"text": mark, "items": [mark]}
        return mark.encode() if kind.holds == "bytes" else mark
    if isinstance(kind, BlindIndex):
        return marks.new(name)
    if isinstance(kind, BlindSet):
        return [marks.new(name)]
    if isinstance(kind, HashBytes):
        return os.urandom(16)
    for key in column.foreign_keys:
        if (referred := rows.ids.get(key.column.table.name)) is not None:
            return referred
    if column.name == "account_id":
        return account
    if (referred := _named_row(column.name, rows)) is not None:
        return referred
    while isinstance(kind, TypeDecorator):
        kind = kind.impl_instance
    if isinstance(kind, DateTime) and column.nullable and column.name not in _WHEN:
        return None  # Deleted, expunged, revoked, dismissed: such a row is in no list.
    found = _plain(kind)
    return found if found is not None else _first_allowed(column, checks) or "x1"


def _named_row(name: str, rows: Rows) -> Any:
    """The row a column names without a foreign key: `order_id`, `folder_id`."""
    if not name.endswith("_id"):
        return None
    return rows.ids.get("users" if name == "user_id" else f"{name.removesuffix('_id')}s")


def _plain(kind: Any) -> Any:
    """A value of the type; None for text, which the constraints decide."""
    if isinstance(kind, DOMAIN) and kind.name in _DOMAINS:
        return _DOMAINS[kind.name]
    if isinstance(kind, Uuid):
        return uuid.uuid4()
    if isinstance(kind, ARRAY):
        return [_plain(kind.item_type) or "x1"]
    if isinstance(kind, Boolean):
        return False
    if isinstance(kind, (Integer, Numeric, Float)):
        return 1
    if isinstance(kind, DateTime):
        return _NOW
    if isinstance(kind, Date):
        return _NOW.date()
    if isinstance(kind, Time):
        return _NOW.time()
    if isinstance(kind, JSON):
        return {}
    if isinstance(kind, LargeBinary):
        return os.urandom(32)
    if isinstance(kind, Enum):
        return next(iter(kind.enum_class)) if kind.enum_class else kind.enums[0]
    return None


def _first_allowed(column: Column[Any], checks: str) -> str | None:
    """The first word a check constraint lets into a text column."""
    found = re.search(rf"\b{column.name}\)*(?:::text\))? = (?:ANY \(+ARRAY\[)?'([^']*)'", checks)
    return found[1] if found else None

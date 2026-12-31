"""
Compares the old database with the new one, item by item.

It shares nothing with the copy but the two databases: the old side is read
with its own queries, the new side through the models, each person's rows
opened with the keys of that person alone, and both are reduced to a
fingerprint per item. An item is a row under its id, so a row that is missing,
one whose content changed, one of another person than before, one that does
not open for its person, and two rows that swapped content are each found and
named by id.

Printed are tables, ids and counts. No content, and no fingerprint.
"""

from __future__ import annotations

import enum
import hashlib
import json
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import ColumnElement, Select, Table, Uuid, cast, func, null, or_, select, text

from mail_verdict.auth.principal import OWNER_USER_ID
from mail_verdict.core.encryption import decrypt
from mail_verdict.database import models as m
from mail_verdict.seal.errors import SealError
from mail_verdict.seal.keys import unsealed
from upgrade.from_v10.people import People
from upgrade.from_v10.source import Source

Say = Callable[[str], None]
Fields = Mapping[str, Any]
SHOWN = 10
# Columns of the new side that hold what several columns of the old side held.
_RESHAPED = frozenset({
    "content_type", "color", "recurrence_id", "starter_kind", "supported_components",
    "envelope", "connection", "draft", "meta", "headline", "content", "snapshot", "name",
    "keywords", "references", "embedding", "arrived_at", "is_group", "visible_at",
})


def fingerprint(fields: Fields) -> bytes:
    """What stands for an item's content: four bytes per field, in the order
    of the field names, so that a difference can be named by field."""
    return b"".join(
        hashlib.sha256(
            json.dumps(_plain(fields[name]), sort_keys=True, ensure_ascii=False).encode()
        ).digest()[:4]
        for name in sorted(fields)
    )


def differing(names: Iterable[str], one: bytes, other: bytes) -> list[str]:
    """The fields in which two fingerprints of one kind differ."""
    return [
        name for at, name in enumerate(sorted(names))
        if one[4 * at:4 * at + 4] != other[4 * at:4 * at + 4]
    ]


def _plain(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "bytes:" + hashlib.sha256(bytes(value)).hexdigest()
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, Mapping):
        return {str(key): _plain(entry) for key, entry in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(entry) for entry in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


@dataclass(frozen=True)
class Kind:
    """
    One table compared.

    Args:
        name: The table, on both sides
        model: Its model
        key: The columns that name a row
        skip: Columns that are not compared: they differ by design, and what
            they stand for is compared in `old` and `new`
        old: Extra fields of the old side, as SQL expressions over `t`
        new: The same fields read off an opened row of the new side
        alive: SQL over `t` that is false for a row of the old side whose
            mail, folder or account no longer exists. Such rows are not moved
        bucket: SQL over `t` naming the row's bucket on the old side, and the
            new side's column for it
        whose: SQL over `t` naming the person the row is of on the old side,
            where neither a `user_id` nor an `account_id` of its own says it
    """

    name: str
    model: Any
    key: tuple[str, ...] = ("id",)
    skip: frozenset[str] = frozenset()
    old: Mapping[str, str] | None = None
    new: Callable[[Any], Fields] | None = None
    alive: str = "true"
    bucket: tuple[str, str] | None = None
    whose: str = ""


_MAIL_SKIP = frozenset({"msg_key", "keywords", "references", "created_at", "updated_at"})
_ENVELOPE = {
    "subject": "t.subject", "from": "t.from_addr", "to": "to_jsonb(t.to_addrs)",
    "cc": "to_jsonb(t.cc_addrs)", "bcc": "to_jsonb(t.bcc_addrs)", "reply_to": "t.reply_to",
    "keywords": "CASE WHEN cardinality(t.keywords) = 0 THEN NULL ELSE to_jsonb(t.keywords) END",
    "references": 'to_jsonb(t."references")', "arrived": "least(t.received_at, t.created_at)",
}
# Since when an archived mail is shown (plan.py's _archived).
_SHOWN = (
    "CASE WHEN t.state = 'glaciered' THEN coalesce(t.visible_at, t.glaciered_at, t.updated_at) "
    "ELSE t.visible_at END"
)
# Whether a card says it is a group: read here from its text by the database,
# as nothing in version 10 kept it.
_GROUP = (
    r"t.kind = 'addressbook' AND regexp_replace(t.data, E'\r?\n[ \t]', '', 'g') "
    r"~* E'(^|\n)(x-addressbookserver-)?kind(;[^:\n]*)?:[ \t]*group[ \t]*(\r|\n|$)'"
)


def _envelope(row: Any) -> Fields:
    envelope = row.envelope
    return {
        **{name: envelope[name] for name in ("subject", "from", "to", "cc", "bcc", "reply_to")},
        "keywords": row.keywords or None, "references": row.references,
        "arrived": row.arrived_at,
    }


def _listed(column: str) -> str:
    """Recipients of a message to send: nobody is an empty list on both sides."""
    return f"CASE WHEN {column} IS NULL OR {column} = 'null' THEN '[]' ELSE {column} END"


_DRAFT = {
    "from": "t.from_addr", "to": _listed("t.to_addrs"), "cc": _listed("t.cc_addrs"),
    "bcc": _listed("t.bcc_addrs"), "subject": "t.subject", "body_text": "t.body_text",
    "body_html": "t.body_html", "in_reply_to": "t.in_reply_to",
    "references": "coalesce(to_jsonb(t.\"references\"), '[]')",
}


# A message put back onto the server as it is has marks and nothing else here.
_WRITTEN_TO_NOBODY: Fields = {"to": [], "cc": [], "bcc": [], "references": []}


def _draft(row: Any) -> Fields:
    draft = {**_WRITTEN_TO_NOBODY, **(row.draft or {})}
    return {name: draft.get(name) for name in _DRAFT}


def _outgoing(row: Any) -> Fields:
    return {**_draft(row), "marks": (row.draft or {}).get("flags") or []}


def _meta(row: Any) -> Fields:
    return {name: row.meta[name] for name in ("filename", "content_type", "content_id")}


_META = {name: f"t.{name}" for name in ("filename", "content_type", "content_id")}
# A kind of file is kept as a media type without parameters; whatever else a
# sender wrote counts as a file nothing is known of (docs of PostIMAP 2).
_BARE = "lower(btrim(split_part(t.content_type, ';', 1)))"
_MEDIA = "'^[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*$'"
_KIND = (
    f"CASE WHEN t.content_type IS NULL THEN NULL WHEN {_BARE} ~ {_MEDIA} THEN {_BARE} "
    "ELSE 'application/octet-stream' END"
)
_KIND_OR_NONE = (
    f"CASE WHEN t.content_type = '' THEN '' WHEN {_BARE} ~ {_MEDIA} THEN {_BARE} "
    "ELSE 'application/octet-stream' END"
)
_TYPED = frozenset({"content_type"})
# A date of a repeating event is kept as digits with T and Z alone.
_DATE = "nullif(left(regexp_replace(t.recurrence_id, '[^0-9TZ]', '', 'g'), 20), '')"
_COMPONENTS = (
    "CASE WHEN t.supported_components IS NOT NULL THEN ARRAY(SELECT c FROM "
    "unnest(t.supported_components) WITH ORDINALITY AS u(c, n) WHERE c = ANY("
    "'{VEVENT,VTODO,VJOURNAL,VFREEBUSY,VAVAILABILITY,VPOLL,VALARM,VTIMEZONE}') ORDER BY n) END"
)
_STARTER = (
    "CASE WHEN t.starter_kind IN ('blank', 'mail', 'rule', 'setup_mail', 'setup_dav', "
    "'fix_account') THEN t.starter_kind ELSE 'blank' END"
)


def _kind(row: Any) -> Fields:
    return {"kind_of_file": row.content_type}


_ACCOUNT_OWNER = "(SELECT user_id FROM account_owners WHERE account_id = {})"
_DAV_OWNER = "(SELECT user_id FROM dav_account_owners WHERE dav_account_id = {})"
# An account that was removed left rows of the server's own tables behind.
_OWNED = "EXISTS (SELECT 1 FROM account_owners o WHERE o.account_id = {}.account_id)"
_OF_AN_ACCOUNT = _OWNED.format("t")
_OF_MESSAGE = "(SELECT account_id FROM messages WHERE id = t.message_id)"
# Whose a row is that names neither a person nor an account itself.
_VIA = "(SELECT o.user_id FROM {} p JOIN account_owners o ON o.account_id = p.account_id " \
    "WHERE p.id = t.{})"
_OF_AN_ORDER = "(SELECT user_id FROM orders WHERE id = t.order_id)"
_OF_A_CHAT = "(SELECT user_id FROM assistant_chats WHERE id = t.chat_id)"
_NOBODY = "NULL::uuid"

KINDS: tuple[Kind, ...] = (
    Kind("accounts", m.Account, whose=_ACCOUNT_OWNER.format("t.id"),
         skip=frozenset({"name", "state", "state_error", "updated_at"}),
         old={"host": "t.imap_host", "port": "t.imap_port", "user": "t.imap_user",
              "smtp_host": "t.smtp_host", "smtp_port": "t.smtp_port", "smtp_user": "t.smtp_user",
              "_name": "t.name", "_imap": "t.imap_password", "_smtp": "t.smtp_password"},
         new=lambda row: {
             "host": row.connection["imap"]["host"], "port": row.connection["imap"]["port"],
             "user": row.connection["imap"]["user"],
             "smtp_host": (row.connection["smtp"] or {}).get("host"),
             "smtp_port": (row.connection["smtp"] or {}).get("port"),
             "smtp_user": (row.connection["smtp"] or {}).get("user"),
             "_name": row.name, "_imap": row.connection["imap"]["password"],
             "_smtp": (row.connection["smtp"] or {}).get("password"),
         }),
    Kind("folders", m.Folder, bucket=("t.account_id", "account_id"),
         skip=frozenset({"total_count", "unread_count", "sync_error", "updated_at"})),
    Kind("messages", m.Message, skip=_MAIL_SKIP, old=_ENVELOPE, new=_envelope,
         bucket=("t.folder_id", "folder_id")),
    Kind("attachments", m.Attachment, bucket=(_OF_MESSAGE, ""), skip=_TYPED,
         whose=_VIA.format("messages", "message_id"),
         old={"kind_of_file": _KIND}, new=_kind,
         alive="EXISTS (SELECT 1 FROM messages e WHERE e.id = t.message_id)"),
    Kind("outbox", m.Outbox, skip=frozenset({"error", "updated_at"}), new=_outgoing,
         old={**_DRAFT, "marks": "coalesce(to_jsonb(t.flags), '[]')"},
         bucket=("t.account_id", "account_id")),
    Kind("outbox_attachments", m.OutboxAttachment, old=_META, new=_meta,
         whose=_VIA.format("outbox", "outbox_id")),
    Kind("glacier_messages", m.GlacierMessage, alive=_OF_AN_ACCOUNT,
         skip=_MAIL_SKIP | {"last_error", "visible_at"},
         old={**_ENVELOPE, "shown": _SHOWN},
         new=lambda row: {**_envelope(row), "shown": row.visible_at},
         bucket=("t.folder_id", "folder_id")),
    Kind("glacier_attachments", m.GlacierAttachment, skip=_TYPED,
         whose=_VIA.format("glacier_messages", "glacier_message_id"),
         alive="EXISTS (SELECT 1 FROM glacier_messages g WHERE g.id = t.glacier_message_id "
               f"AND {_OWNED.format('g')})",
         old={"kind_of_file": _KIND}, new=_kind),
    Kind("dav_accounts", m.DavAccount, whose=_DAV_OWNER.format("t.id"),
         skip=frozenset({"name", "state", "state_error", "error_count", "updated_at"}),
         old={"url": "t.url", "username": "t.username", "_name": "t.name",
              "_password": "t.password"},
         new=lambda row: {"url": row.connection["url"], "username": row.connection["username"],
                          "_name": row.name, "_password": row.connection["password"]}),
    Kind("dav_collections", m.DavCollection, whose=_DAV_OWNER.format("t.account_id"),
         bucket=("t.account_id", "account_id"),
         skip=frozenset({"total_count", "sync_error", "updated_at", "color",
                         "supported_components"}),
         old={"colour": "CASE WHEN btrim(t.color) ~ '^#[0-9A-Fa-f]{3,8}$' THEN btrim(t.color) END",
              "components": _COMPONENTS},
         new=lambda row: {"colour": row.color, "components": row.supported_components}),
    Kind("dav_objects", m.DavObject, whose=_DAV_OWNER.format("t.account_id"),
         bucket=("t.collection_id", "collection_id"),
         skip=frozenset({"updated_at"}),
         old={"uid": "t.uid", "summary": "t.summary", "tz": "t.dtstart_tz",
              "organizer": "t.organizer", "attendees": "t.attendees",
              "emails": "to_jsonb(t.emails)", "group": _GROUP},
         new=lambda row: {"group": row.is_group, **{
             name: (row.envelope or {}).get(name) for name in (
                 "uid", "summary", "tz", "organizer", "attendees", "emails")}}),
    Kind("user_identities", m.UserIdentity, key=("subject",)),
    Kind("sign_ins", m.SignIn),
    Kind("user_settings", m.UserSetting, key=("user_id", "category")),
    Kind("account_prefs", m.AccountPrefs, key=("account_id",), alive=_OF_AN_ACCOUNT),
    Kind("folder_prefs", m.FolderPrefs, key=("folder_id",),
         whose=_VIA.format("folders", "folder_id"),
         alive="EXISTS (SELECT 1 FROM folders f WHERE f.id = t.folder_id)"),
    Kind("unified_views", m.UnifiedView),
    Kind("identities", m.Identity, alive=_OF_AN_ACCOUNT),
    Kind("image_exceptions", m.ImageException, alive=_OF_AN_ACCOUNT),
    Kind("calendar_prefs", m.CalendarPrefs, key=("collection_id",),
         whose="(SELECT o.user_id FROM dav_collections c JOIN dav_account_owners o "
               "ON o.dav_account_id = c.account_id WHERE c.id = t.collection_id)",
         alive="EXISTS (SELECT 1 FROM dav_collections c WHERE c.id = t.collection_id)"),
    Kind("retention_entries", m.RetentionEntry, key=("message_id",), alive=_OF_AN_ACCOUNT),
    Kind("verdicts", m.Verdict, skip=frozenset({"msg_key"}), alive=_OF_AN_ACCOUNT),
    Kind("mail_tags", m.MailTag,
         whose=f"coalesce({_VIA.format('messages', 'mail_id')}, "
               f"{_VIA.format('glacier_messages', 'mail_id')})",
         alive="EXISTS (SELECT 1 FROM messages e WHERE e.id = t.mail_id) OR "
               "EXISTS (SELECT 1 FROM glacier_messages g WHERE g.id = t.mail_id "
               f"AND {_OWNED.format('g')})"),
    Kind("pipeline_revisions", m.PipelineRevision, key=("revision",)),
    Kind("pipeline_runs", m.PipelineRun, alive=_OF_AN_ACCOUNT,
         skip=frozenset({"msg_key", "skip_reason"})),
    Kind("message_embeddings", m.MessageEmbedding, alive=_OF_AN_ACCOUNT,
         skip=frozenset({"msg_key", "embedding", "source_hash"}),
         old={"has_vector": "t.embedding IS NOT NULL"},
         new=lambda row: {"has_vector": row.embedding is not None}),
    Kind("webhook_deliveries", m.WebhookDelivery, skip=frozenset({"msg_key"}),
         alive=_OF_AN_ACCOUNT),
    Kind("pending_sends", m.PendingSend, old=_DRAFT, new=_draft, alive=_OF_AN_ACCOUNT),
    Kind("pending_send_attachments", m.PendingSendAttachment, old=_META, new=_meta,
         whose=_VIA.format("pending_sends", "pending_send_id"),
         alive="EXISTS (SELECT 1 FROM pending_sends p WHERE p.id = t.pending_send_id "
               f"AND {_OWNED.format('p')})"),
    Kind("alerts", m.Alert, skip=frozenset({"dedupe_key", "recurrence_id"}),
         alive="t.user_id IS NOT NULL", old={"which_date": _DATE},
         new=lambda row: {"which_date": row.recurrence_id}),
    Kind("calendar_intake", m.CalendarIntake, alive=_OF_AN_ACCOUNT,
         skip=frozenset({"msg_key", "recurrence_id"}),
         old={"which_date": _DATE}, new=lambda row: {"which_date": row.recurrence_id}),
    Kind("calendar_event_sources", m.CalendarEventSource, key=("object_id",),
         alive=_OF_AN_ACCOUNT,
         skip=frozenset({"msg_key"})),
    Kind("orders", m.Order,
         old={"merchant": "t.merchant", "subject": "t.subject", "status": "t.status",
              "preview": "t.summary_preview"},
         new=lambda row: {name: row.headline.get(name) for name in (
             "merchant", "subject", "status", "preview")}),
    Kind("order_files", m.OrderFile, skip=_TYPED, old={"kind_of_file": _KIND_OR_NONE},
         new=_kind),
    Kind("order_documents", m.OrderDocument, whose=_OF_AN_ORDER,
         skip=frozenset({"msg_key", "content_type"}),
         old={"kind_of_file": _KIND_OR_NONE}, new=_kind),
    Kind("order_facts", m.OrderFact, whose=_OF_AN_ORDER,
         old={"label": "t.label", "value": "t.value", "carrier": "t.carrier"},
         new=lambda row: {name: row.content.get(name) for name in ("label", "value", "carrier")}),
    Kind("order_mails", m.OrderMail, whose=_OF_AN_ORDER, skip=frozenset({"msg_key"}),
         old={"subject": "t.subject", "from": "t.from_addr"},
         new=lambda row: {name: (row.snapshot or {}).get(name) for name in ("subject", "from")}),
    Kind("order_jobs", m.OrderJob, skip=frozenset({"msg_key"}),
         whose=f"coalesce({_ACCOUNT_OWNER.format('t.account_id')}, {_OF_AN_ORDER}, "
               "(SELECT user_id FROM order_files WHERE id = t.file_id))",
         # Whose a job is, its mail account, its order or its file says. With all three
         # gone it is nobody's.
         alive=f"{_OF_AN_ACCOUNT} OR EXISTS (SELECT 1 FROM orders r WHERE r.id = t.order_id) "
               "OR EXISTS (SELECT 1 FROM order_files f WHERE f.id = t.file_id)"),
    Kind("assistant_chats", m.AssistantChat, skip=frozenset({"starter_kind"}),
         old={"title": "t.title", "preview": "t.preview", "opened_from": _STARTER},
         new=lambda row: {
             **{name: (row.headline or {}).get(name) for name in ("title", "preview")},
             "opened_from": row.starter_kind,
         }),
    Kind("assistant_items", m.AssistantItem, whose=_OF_A_CHAT),
    Kind("assistant_model_messages", m.AssistantModelMessage, whose=_OF_A_CHAT),
    Kind("assistant_runs", m.AssistantRun, whose=_OF_A_CHAT),
    Kind("assistant_attachments", m.AssistantAttachment, whose=_OF_A_CHAT, skip=_TYPED,
         old={"kind_of_file": _KIND_OR_NONE}, new=_kind),
    Kind("assistant_notes", m.AssistantNotes, key=("user_id",)),
    Kind("settings", m.Setting, key=("category",), whose=_NOBODY),
    Kind("llm_usage", m.LlmUsage),
)

# A row that names a mail by its row id names it by key too.
_SAME_MAIL = (
    ("verdicts", "mail_id"), ("pipeline_runs", "message_id"),
    ("message_embeddings", "message_id"), ("order_mails", "message_id"),
    ("order_jobs", "message_id"), ("webhook_deliveries", "message_id"),
)


@dataclass
class Difference:
    """What one table's comparison found."""

    equal: int = 0
    changed: list[str] | None = None
    only_old: list[str] | None = None
    only_new: list[str] | None = None

    @property
    def clean(self) -> bool:
        """Whether both sides hold the same."""
        return not (self.changed or self.only_old or self.only_new)


async def _old_side(
    source: Source, kind: Kind, columns: Iterable[str],
) -> tuple[dict[str, bytes], list[str]]:
    names = [name for name in columns if name not in kind.skip]
    whose = kind.whose or (
        "t.user_id" if "user_id" in names else _ACCOUNT_OWNER.format("t.account_id")
    )
    more = {**(kind.old or {}), "whose": whose}
    extra = "".join(f', {expr} AS "x_{name}"' for name, expr in more.items())
    query = (
        "SELECT " + ", ".join(f't."{name}"' for name in names) + extra
        + f' FROM "{kind.name}" t WHERE {kind.alive}'
    )
    found = {}
    async for row in source.stream(query, large=True):
        fields = {name: row[name] for name in names}
        fields |= {name: row[f"x_{name}"] for name in more}
        for name in ("_imap", "_smtp", "_password"):
            if name in fields:
                fields[name] = source.mailbox_password(fields[name])
        if "_name" in fields:
            fields["_name"] = fields["_name"].partition("/")[2] or fields["_name"]
        found["|".join(str(row[name]) for name in kind.key)] = fingerprint(fields)
    return found, [*names, *more]


# Which row a row belongs to that names neither a person nor an account itself.
_PARENTS: Mapping[str, tuple[Any, str]] = {
    "attachments": (m.Message, "message_id"),
    "outbox_attachments": (m.Outbox, "outbox_id"),
    "glacier_attachments": (m.GlacierMessage, "glacier_message_id"),
    "pending_send_attachments": (m.PendingSend, "pending_send_id"),
}


def _person_of(table: Table) -> ColumnElement[Any]:
    """Whose a row of the new side is."""
    if "user_id" in table.c:
        return table.c.user_id
    if "key_holder_id" in table.c:
        return table.c.key_holder_id
    if "account_id" in table.c:
        return func.coalesce(*(
            select(owner.key_holder_id).where(owner.id == table.c.account_id)
            .correlate(table).scalar_subquery()
            for owner in (m.Account, m.DavAccount)
        ))
    if table.name in _PARENTS:
        model, column = _PARENTS[table.name]
        parent = model.__table__
        return (
            select(_person_of(parent)).where(parent.c.id == table.c[column])
            .correlate(table).scalar_subquery()
        )
    return cast(null(), Uuid)


async def _rows_of(
    people: People, kind: Kind, names: list[str], unopened: dict[str, uuid.UUID | None],
) -> AsyncIterator[tuple[uuid.UUID | None, Any]]:
    """Every row of the new side with the person it is of, opened with that
    person's keys alone. One that does not open is noted in `unopened`."""
    table = kind.model.__table__
    wanted = [table.c[name] for name in dict.fromkeys([*names, *kind.key])]
    if kind.new is not None:
        have = {column.name for column in wanted}
        wanted += [c for c in table.c if c.name in _RESHAPED and c.name not in have]
    whose = _person_of(table)
    everybody = sorted(await people.with_keys())
    for person in (*everybody, None):
        mine = whose == person if person is not None else or_(
            whose.is_(None), whose.not_in(everybody),
        )
        with unsealed(None if person is None else people.ring(person)):
            read: set[str] = set()
            try:
                async for row in _stream(people, select(*wanted).where(mine)):
                    read.add(_id_of(kind, row))
                    yield person, row
                continue
            except SealError:
                pass
            # Which of them it is: each by itself.
            keys = [table.c[name] for name in kind.key]
            async with people.db.session() as session:
                ids = (await session.execute(select(*keys).where(mine))).all()
            for key in ids:
                if _id_of(kind, key) in read:
                    continue
                one = select(*wanted).where(*(c == v for c, v in zip(keys, key, strict=True)))
                try:
                    async for row in _stream(people, one):
                        yield person, row
                except SealError:
                    unopened[_id_of(kind, key)] = person


async def _stream(people: People, query: Select[Any]) -> AsyncIterator[Any]:
    async with people.db.session() as session:
        async for row in await session.stream(query.execution_options(yield_per=20)):
            yield row


def _id_of(kind: Kind, row: Any) -> str:
    return "|".join(str(getattr(row, name)) for name in kind.key)


async def _new_side(
    people: People, kind: Kind, columns: Iterable[str], unopened: dict[str, uuid.UUID | None],
) -> dict[str, bytes]:
    table = kind.model.__table__
    names = [name for name in columns if name not in kind.skip and name in table.c]
    found = {}
    async for person, row in _rows_of(people, kind, names, unopened):
        fields = {name: getattr(row, name) for name in names}
        if kind.new is not None:
            fields |= kind.new(row)
        found[_id_of(kind, row)] = fingerprint({**fields, "whose": person})
    return found


async def run(source: Source, people: People, say: Say) -> int:
    """
    Compare everything. Returns 0 when both sides hold the same.

    Args:
        source: The old database
        people: The new one, everybody unlocked
        say: Where the lines go
    """
    columns: dict[str, list[str]] = {}
    for row in await source.all(
        "SELECT table_name, column_name, udt_name FROM information_schema.columns "
        "WHERE table_schema = 'public' ORDER BY table_name, ordinal_position"
    ):
        if row["udt_name"] not in ("tsvector", "halfvec"):
            columns.setdefault(row["table_name"], []).append(row["column_name"])
    failed = False
    say(f"{'table':28} {'equal':>8} {'changed':>8} {'only old':>9} {'only new':>9}")
    for kind in KINDS:
        table = kind.model.__table__
        # Same-named columns only: a column one side lacks is in `old`/`new` or skipped.
        shared = [name for name in columns[kind.name] if name in table.c]
        old, names = await _old_side(source, kind, shared)
        unopened: dict[str, uuid.UUID | None] = {}
        new = await _new_side(people, kind, shared, unopened)
        found = Difference(
            equal=sum(1 for key, value in old.items() if new.get(key) == value),
            changed=sorted(k for k, v in old.items() if k in new and new[k] != v),
            only_old=sorted(old.keys() - new.keys() - unopened.keys()),
            only_new=sorted(new.keys() - old.keys()),
        )
        say(
            f"{kind.name:28} {found.equal:>8} {len(found.changed or []):>8} "
            f"{len(found.only_old or []):>9} {len(found.only_new or []):>9}"
        )
        if kind.alive != "true" and (gone := await source.value(
            f'SELECT count(*) FROM "{kind.name}" t WHERE NOT ({kind.alive})'
        )):
            say(f"  {gone} more in the old database are about something that is gone, not moved")
        for row_id, person in sorted(unopened.items())[:SHOWN]:
            say(f"  {kind.name} {row_id}: does not open with the keys of person {person}")
        if unopened:
            failed = True
            say(f"  {len(unopened)} rows do not open for the person they are of")
        if not found.clean:
            failed = True
            for what, ids in (("changed", found.changed), ("only in the old database",
                              found.only_old), ("only in the new database", found.only_new)):
                for row_id in (ids or [])[:SHOWN]:
                    where = ""
                    if what == "changed":
                        where = " in " + ", ".join(differing(names, old[row_id], new[row_id]))
                    say(f"  {kind.name} {row_id}: {what}{where}")
        if kind.bucket is not None:
            await _per_bucket(source, people, kind, say)
    failed = await _archive_bytes(source, people, say) or failed
    failed = await _instance_values(source, people, say) or failed
    failed = await _same_mail(people, say) or failed
    say("DIFFERENT: see the lines above" if failed else "EQUAL: both databases hold the same")
    return 1 if failed else 0


async def _per_bucket(source: Source, people: People, kind: Kind, say: Say) -> None:
    """Counts per account, folder or calendar, for the eye."""
    expression, column = kind.bucket  # type: ignore[misc]
    if not column:
        return
    old = Counter({
        str(row["bucket"]): row["rows"] for row in await source.all(
            f'SELECT {expression} AS bucket, count(*) AS rows FROM "{kind.name}" t '
            f"WHERE {kind.alive} GROUP BY 1"
        )
    })
    async with people.db.session() as session:
        new = Counter({
            str(bucket): rows for bucket, rows in await session.execute(text(
                f'SELECT {column}, count(*) FROM "{kind.name}" GROUP BY 1'
            ))
        })
    for bucket in sorted(old.keys() | new.keys()):
        mark = "" if old[bucket] == new[bucket] else "   <-- differs"
        say(f"  {column} {bucket}: {old[bucket]} old, {new[bucket]} new{mark}")


async def _archive_bytes(source: Source, people: People, say: Say) -> bool:
    """The size of what exists nowhere else, counted on both sides."""
    old = await source.value(
        "SELECT (SELECT coalesce(sum(octet_length(t.raw_source)), 0) FROM glacier_messages t "
        f"WHERE {_OF_AN_ACCOUNT}) + "
        "(SELECT coalesce(sum(octet_length(a.data)), 0) FROM glacier_attachments a "
        f"JOIN glacier_messages t ON t.id = a.glacier_message_id WHERE {_OF_AN_ACCOUNT})"
    )
    new = 0
    for model, column in ((m.GlacierMessage, "raw_source"), (m.GlacierAttachment, "data")):
        kind = Kind(model.__tablename__, model)
        # One that does not open was named with its table.
        async for _, row in _rows_of(people, kind, [column], {}):
            new += len(getattr(row, column) or b"")
    say(f"archive: {old} bytes old, {new} bytes new")
    return bool(old != new)


async def _instance_values(source: Source, people: People, say: Say) -> bool:
    """What the instance's key encrypts opens to the same on both sides."""
    different = 0
    instance_key = people.ways._instance_key  # noqa: SLF001
    for table, key, column in (
        ("provider_credentials", "provider", "encrypted_key"),
        ("vapid_keypair", "id", "encrypted_private_key"),
    ):
        old = {
            str(row[key]): source.server_secret(row[column])
            for row in await source.all(f"SELECT {key}, {column} FROM {table}")
        }
        async with people.db.session() as session:
            new = {
                str(name): decrypt(bytes(value), instance_key)
                for name, value in await session.execute(text(
                    f"SELECT {key}, {column} FROM {table}"
                ))
            }
        # A key pair for notifications is made by the new server where the old one had none.
        names = old.keys() if table == "vapid_keypair" else old.keys() | new.keys()
        different += sum(1 for name in names if old.get(name) != new.get(name))
        say(f"{table}: {len(old)} old, {len(new)} new")
    # A secret of the instance is one of each person whose current rules use it, else the owner's.
    old_secrets = {
        (row["name"], str(person)): source.server_secret(row["encrypted_value"])
        for row in await source.all(
            "WITH current AS (SELECT DISTINCT ON (user_id) user_id, document::text AS rules "
            "FROM pipeline_revisions ORDER BY user_id, revision DESC) "
            "SELECT s.name, s.encrypted_value, ARRAY(SELECT c.user_id FROM current c "
            "WHERE position('{{secret:' || s.name || '}}' IN c.rules) > 0 "
            "OR position('{{oauth:' || s.name || '}}' IN c.rules) > 0) AS people FROM secrets s"
        ) for person in row["people"] or [OWNER_USER_ID]
    }
    unopened: dict[str, uuid.UUID | None] = {}
    new_secrets = {
        (row.name, str(person)): row.value
        async for person, row in _rows_of(
            people, Kind("secrets", m.Secret), ["name", "value"], unopened,
        )
    }
    different += sum(
        1 for key in old_secrets.keys() | new_secrets.keys()
        if old_secrets.get(key) != new_secrets.get(key)
    )
    say(f"secrets: {len(old_secrets)} old, {len(new_secrets) + len(unopened)} new")
    if different:
        say(f"  {different} of these do not open to the same value, for the same people")
    return bool(different)


async def _same_mail(people: People, say: Say) -> bool:
    """Rows that name a mail by row id carry that mail's key."""
    wrong = 0
    async with people.db.session() as session:
        for table, column in _SAME_MAIL:
            wrong += await session.scalar(text(
                f"SELECT count(*) FROM {table} t JOIN messages e ON e.id = t.{column} "
                "WHERE t.msg_key <> e.msg_key"
            )) or 0
    say(f"rows naming a mail by another key than the mail's own: {wrong}")
    return bool(wrong)

"""
What happens to every table of the old schema.

`TABLES` names each one once, in the order they are written: `moved` (rows
keep their ids and are sealed on the way in), `rebuilt` (the new version makes
it again from what was moved) or `left` (stays in the old database, with the
reason). A table the old schema has and this list does not stops the run.

A moved table has a query on the old database and, where the two schemas
differ in more than sealing, a function that turns a row's values into the new
ones. A query selects `t.{cols}`, the table's own columns, and beside them
`_user` (whose keys seal the row) and `_account` (which mail or DAV account's
key, if one does).

Mail refers to mail by `msg_key`. The old one was the Message-ID header in
plain text; the new one is a keyed hash of that header and the sender
(seal/codec.py → `msg_key_content`). `MessageKeys` works the new one out for
every row that carries the old.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from mail_verdict.core.encryption import EncryptionError, decrypt, encrypt
from mail_verdict.database import models as m
from mail_verdict.embeddings.vectors import pack
from mail_verdict.push.browser import endpoint_hash
from mail_verdict.seal.codec import msg_key_content
from upgrade.from_v10.people import People
from upgrade.from_v10.source import Row, Source

MSG_KEY = "message.msg_key"
SNIPPET_LENGTH = 200
# What JavaScript's \s matches: the sync service folds and trims white space with it.
_EDGES = "".join(map(chr, (
    9, 10, 11, 12, 13, 32, 0xA0, 0x1680, *range(0x2000, 0x200B), 0x2028, 0x2029, 0x202F,
    0x205F, 0x3000, 0xFEFF,
)))
_S = f"[{re.escape(_EDGES)}]"
_SPACE = re.compile(f"{_S}+")
_CODE = re.compile(r"[^a-z0-9_]+")
_SECRET_IDS = uuid.UUID("6f1d0c1e-8c58-4d0e-9d0b-2a51d8c7a0e1")

Values = dict[str, Any]


def old_msg_key(row: Row) -> str:
    """The key version 10 gave a message: its Message-ID header, or a hash of
    what else identifies it."""
    if row["message_id"]:
        key: str = row["message_id"]
        return key
    received = row["received_at"]
    parts = (
        str(row["account_id"]), row["from_addr"] or "", row["subject"] or "",
        received.isoformat() if received is not None else "",
        str(row["size_bytes"]) if row["size_bytes"] is not None else "",
    )
    return "sha256:" + hashlib.sha256("\x1f".join(parts).encode()).hexdigest()


def new_key_content(row: Row) -> bytes:
    """What the new key of a message row is the hash of."""
    return msg_key_content(
        row["message_id"], row["from_addr"], row["subject"], row["received_at"],
        row["size_bytes"],
    )


class MessageKeys:
    """The new key of every message the old database holds, in the mailbox or
    in the archive, by row id and by old key."""

    def __init__(self) -> None:
        self._by_id: dict[uuid.UUID, tuple[uuid.UUID, str, bytes]] = {}
        self._by_old: dict[tuple[uuid.UUID, str], set[bytes]] = {}

    @classmethod
    async def read(cls, source: Source) -> MessageKeys:
        """Read them all; a few hundred bytes per message."""
        keys = cls()
        query = (
            "SELECT id, account_id, message_id, from_addr, subject, received_at, size_bytes, "
            "{key} AS msg_key FROM {table}"
        )
        for table, key in (("messages", "NULL::text"), ("glacier_messages", "msg_key")):
            async for row in source.stream(query.format(table=table, key=key)):
                old = row["msg_key"] or old_msg_key(row)
                content = new_key_content(row)
                keys._by_id[row["id"]] = (row["account_id"], old, content)
                keys._by_old.setdefault((row["account_id"], old), set()).add(content)
        return keys

    def of_row(self, row_id: uuid.UUID) -> bytes:
        """The content of a message row's own key."""
        return self._by_id[row_id][2]

    def content(
        self, account_id: uuid.UUID, old: str, row_id: uuid.UUID | None, sender: str | None,
    ) -> tuple[bytes, bool]:
        """
        What the new key of the message an old key names is the hash of.

        Args:
            account_id: The account
            old: The old key
            row_id: The message row the referring row names, if any
            sender: The sender the referring row recorded, if any

        Returns:
            The content, and whether it is certain. It is not when the message
            is gone and the row did not record its sender: the key then stands
            for the row and matches no mail
        """
        if (known := self._by_id.get(row_id)) is not None and known[:2] == (account_id, old):  # type: ignore[arg-type]
            return known[2], True
        header = not old.startswith("sha256:")
        if header and sender is not None:
            return msg_key_content(old, sender, None, None, None), True
        found = self._by_old.get((account_id, old), set())
        if len(found) == 1:
            return next(iter(found)), True
        if found:
            # Several senders used one Message-ID and the row names none.
            return min(found), False
        return (msg_key_content(old, "", None, None, None) if header else old.encode()), False


@dataclass
class Context:
    """What a shaping function works with."""

    source: Source
    people: People
    keys: MessageKeys
    instance_key: str
    owner_id: uuid.UUID
    table: str = ""
    uncertain: Counter[str] = field(default_factory=Counter)
    # For a table of the instance's: the row that is there under the same key.
    current: Any = None

    def msg_key(
        self, row: Row, *, account: str = "account_id", key: str = "msg_key",
        row_id: str | None = None, sender: str | None = None,
    ) -> bytes | None:
        """The new `msg_key` for a row that carries an old one."""
        if row[key] is None:
            return None
        content, certain = self.keys.content(
            row[account], row[key], row[row_id] if row_id else None,
            row[sender] if sender else None,
        )
        if not certain:
            self.uncertain[self.table] += 1
        return self.hash(row["_user"], row[account], content)

    def hash(self, user_id: uuid.UUID, account_id: uuid.UUID, content: bytes) -> bytes:
        """A `msg_key` of one account."""
        return self.people.account_key(user_id, account_id).blind_hash(content, MSG_KEY)


Shape = Callable[[Context, Row, Values], Values | None]


@dataclass(frozen=True)
class Table:
    """One table of the old schema and what becomes of it."""

    name: str
    how: Literal["moved", "rebuilt", "left"]
    why: str
    model: Any = None
    query: str = ""
    key: tuple[str, ...] = ("id",)
    shape: Shape | None = None
    # Written as the role that owns PostIMAP's tables, with its triggers off.
    owner: bool = False
    large: bool = False
    # Belongs to the instance: the old values take the place of what is there.
    replace: bool = False


# --- helpers ---------------------------------------------------------------------------------


# Lines a mail client or a newsletter puts before what somebody wrote.
_NOT_WRITTEN = (
    re.compile(r"^[_\-=]{3,}$"),
    re.compile(r"^[_\-=]{3,}.{0,60}[_\-=]{3,}$"),
    re.compile(
        r"^\*?(?:Von|From|Gesendet|Sent|Date|Datum|An|To|Cc|Kopie|Betreff|Subject|Reply-To|"
        rf"Antwort an){_S}*:",
        re.I,
    ),
    re.compile(
        r"view (?:this |it )?(?:email |post |message )?(?:in|on) (?:your |the )?(?:browser|web)",
        re.I,
    ),
    re.compile(r"im browser (?:lesen|ansehen|anzeigen|öffnen)", re.I),
    re.compile(rf"^[(<]?https?://[^{re.escape(_EDGES)}]+[)>]?$", re.I),
)
_LINE_END = re.compile(r"\r\n|[\r\n]")


def _units(text: str, count: int) -> str:
    """The first `count` UTF-16 units of a text, which is how JavaScript cuts."""
    cut = text.encode("utf-16-le", "surrogatepass")[: 2 * count]
    return cut.decode("utf-16-le", "surrogatepass")


def snippet_of(text: str | None) -> str:
    """The first words somebody wrote, as the sync service finds them (its
    message-sync.ts → `snippetOf`): lines a mail client put before them left
    out, white space folded, 200 characters."""
    if not text:
        return ""
    beginning = _units(text.lstrip(_EDGES), 20_000)
    written = " ".join(
        line for line in _LINE_END.split(beginning)
        if not any(pattern.search(_units(line.strip(_EDGES), 500)) for pattern in _NOT_WRITTEN)
    )
    folded = _SPACE.sub(" ", written.strip(_EDGES) or beginning).strip(_EDGES)
    first = _units(folded, 2 * SNIPPET_LENGTH).encode("utf-16-le", "surrogatepass")
    return first.decode("utf-16-le", "replace")[:SNIPPET_LENGTH]


_MEDIA_TYPE = re.compile(r"^[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*$")
_COLOUR = re.compile(r"^#[0-9A-Fa-f]{3,8}$")
_COMPONENTS = frozenset(
    {"VEVENT", "VTODO", "VJOURNAL", "VFREEBUSY", "VAVAILABILITY", "VPOLL", "VALARM", "VTIMEZONE"}
)


def media_type(stated: str | None) -> str:
    """A kind of file in the form the new schema takes: a media type without
    parameters, and `application/octet-stream` for anything else a sender
    wrote (the sync service's mime-parser.ts → `mediaType`)."""
    kind = (stated or "").split(";")[0].strip(_EDGES).lower()
    return kind if len(kind) <= 255 and _MEDIA_TYPE.match(kind) else "application/octet-stream"


_NOT_A_DATE = re.compile(r"[^0-9TZ]")
STARTER_KINDS = frozenset({"blank", "mail", "rule", "setup_mail", "setup_dav", "fix_account"})


def recurrence_id(stored: str | None) -> str | None:
    """Which date of a repeating event, as digits with T and Z and nothing
    between them: the one form the new schema takes."""
    bare = _NOT_A_DATE.sub("", stored or "")[:20]
    return bare or None


def _dated(ctx: Context, row: Row, values: Values) -> Values:
    values["recurrence_id"] = recurrence_id(row["recurrence_id"])
    return values


def _file_type(ctx: Context, row: Row, values: Values) -> Values:
    """A file of the server's own: its kind in that form, or none stated."""
    values["content_type"] = media_type(row["content_type"]) if row["content_type"] else ""
    return values


def _code(text: str | None) -> str | None:
    """A reason as the short code the new schema takes."""
    if text is None:
        return None
    return _CODE.sub("_", text.lower()).strip("_")[:40] or "other"


def _drop(values: Values, *names: str) -> Values:
    for name in names:
        values.pop(name, None)
    return values


def _without_error(*columns: str) -> Shape:
    """Leave a passing failure behind: the service writes it again if it lasts."""

    def shape(ctx: Context, row: Row, values: Values) -> Values:
        for column in columns:
            values[column], values[f"{column}_class"] = None, None
        return values

    return shape


def _refusal(ctx: Context, row: Row, values: Values) -> Values:
    """A change a server refused for good. Version 10 kept no class of error."""
    values["error_class"] = None if row["error"] is None else "server_refused"
    return values


def display_name(stored: str, user_id: uuid.UUID) -> str:
    """An account's name without the owner's id version 10 put before it."""
    return stored.removeprefix(f"{user_id}/")


# --- mail --------------------------------------------------------------------------------------


def _mail(ctx: Context, row: Row, values: Values) -> Values:
    """A message of the mailbox or the archive."""
    values = _drop(
        values, "subject", "from_addr", "to_addrs", "cc_addrs", "bcc_addrs", "reply_to",
        "content_sha256", "glacier_created_at", "glacier_updated_at",
    )
    values["envelope"] = {
        "subject": row["subject"], "from": row["from_addr"], "to": row["to_addrs"],
        "cc": row["cc_addrs"], "bcc": row["bcc_addrs"], "reply_to": row["reply_to"],
        "snippet": snippet_of(row["body_text"]),
    }
    values["msg_key"] = ctx.hash(row["_user"], row["account_id"], ctx.keys.of_row(row["id"]))
    values["keywords"] = list(row["keywords"]) or None
    values["references"] = None if row["references"] is None else list(row["references"])
    # A removal that was asked for is done: nothing may wait for the mail
    # server when the copy starts. One the server refused stays as it was.
    values["removed_at"] = row["_removed"]
    return values


def _message(ctx: Context, row: Row, values: Values) -> Values:
    """When it arrived was never stored. The earlier of the sender's date and
    the day it was first copied is never too late, so no old mail is new."""
    values = _mail(ctx, row, values)
    values["arrived_at"] = min(filter(None, (row["received_at"], row["created_at"])))
    return values


def _archived(ctx: Context, row: Row, values: Values) -> Values:
    return _mail(ctx, row, values)


def _attachment(ctx: Context, row: Row, values: Values) -> Values:
    values["is_inline"] = row["_inline"]
    values["content_type"] = None if row["content_type"] is None else media_type(
        row["content_type"]
    )
    return values


def _draft(row: Row, *, flags: bool) -> Values:
    draft = {
        "from": row["from_addr"], "to": row["to_addrs"] or [], "cc": row["cc_addrs"] or [],
        "bcc": row["bcc_addrs"] or [], "subject": row["subject"],
        "body_text": row["body_text"], "body_html": row["body_html"],
        "in_reply_to": row["in_reply_to"],
        "references": list(row["references"] or []),
    }
    if flags:
        draft["flags"] = list(row["flags"] or [])
    return draft


_DRAFT_COLUMNS = (
    "from_addr", "to_addrs", "cc_addrs", "bcc_addrs", "subject", "body_text", "body_html",
    "in_reply_to", "references", "flags",
)


def _outbox(ctx: Context, row: Row, values: Values) -> Values:
    values = _drop(values, *_DRAFT_COLUMNS)
    values["draft"] = None if row["kind"] == "append" else _draft(row, flags=True)
    if row["kind"] == "append" and row["flags"]:
        values["draft"] = {"flags": list(row["flags"])}
    values["error_class"] = None if row["error"] is None else "server_refused"
    sent = row["sent_message_id"]
    values["sent_msg_key"] = None if sent is None else ctx.hash(
        row["_user"], row["account_id"],
        ctx.keys.content(row["account_id"], sent, None, row["from_addr"])[0],
    )
    return values


def _file_meta(ctx: Context, row: Row, values: Values) -> Values:
    values = _drop(values, "filename", "content_type", "content_id")
    values["meta"] = {
        "filename": row["filename"], "content_type": row["content_type"],
        "content_id": row["content_id"],
    }
    values["data"] = row["data"] if row["data"] is not None else b""
    return values


def _pending_send(ctx: Context, row: Row, values: Values) -> Values:
    values = _drop(values, *_DRAFT_COLUMNS)
    values["draft"] = _draft(row, flags=False)
    return values


# --- calendars and contacts --------------------------------------------------------------------


def _collection(ctx: Context, row: Row, values: Values) -> Values:
    values["href_hash"] = row["href"]
    values["sync_error"], values["sync_error_class"] = None, None
    # Both in the forms the sync service keeps (its dav/client.ts).
    colour = (row["color"] or "").strip()
    values["color"] = colour if _COLOUR.match(colour) else None
    values["supported_components"] = None if row["supported_components"] is None else [
        name for name in row["supported_components"] if name in _COMPONENTS
    ]
    return values


def _is_group(card: str) -> bool:
    """Whether a contact is a group (the sync service's codec.ts → `isGroupCard`)."""
    unfolded = card.replace("\r\n ", "").replace("\n ", "").lower()
    return any(
        line.split(":", 1)[-1].strip() == "group"
        for line in unfolded.splitlines()
        if line.split(":", 1)[0].split(";", 1)[0] in ("kind", "x-addressbookserver-kind")
    )


def _dav_object(ctx: Context, row: Row, values: Values) -> Values:
    values = _drop(
        values, "uid", "summary", "dtstart_tz", "organizer", "attendees", "emails",
    )
    values["href_hash"] = row["href"]
    values["uid_hash"] = None if row["uid"] is None else ctx.people.account_key(
        row["_user"], row["account_id"]
    ).blind_hash(row["uid"], "dav_object.uid")
    values["envelope"] = {
        "uid": row["uid"], "summary": row["summary"], "tz": row["dtstart_tz"],
        "organizer": row["organizer"], "attendees": row["attendees"],
        "emails": None if row["emails"] is None else list(row["emails"]),
    }
    values["is_group"] = row["kind"] == "vcard" and _is_group(row["data"])
    return values


def _intake(ctx: Context, row: Row, values: Values) -> Values:
    values["msg_key"] = ctx.msg_key(row)
    if "recurrence_id" in row.keys():
        values["recurrence_id"] = recurrence_id(row["recurrence_id"])
    return values


def _set_aside(ctx: Context, row: Row, values: Values) -> Values | None:
    """`mail:<account>:<old key>` names the mail by its new key in hex."""
    kind, _, rest = row["item"].partition(":")
    if kind != "mail":
        return values
    account, _, old = rest.partition(":")
    account_id = uuid.UUID(account)
    if not ctx.people.has_account(row["_user"], account_id):
        return None
    content, certain = ctx.keys.content(account_id, old, None, None)
    if not certain:
        ctx.uncertain[ctx.table] += 1
    values["item"] = f"mail:{account}:{ctx.hash(row['_user'], account_id, content).hex()}"
    return values


# --- what the server keeps about mail ----------------------------------------------------------


def _keyed(row_id: str | None = None, sender: str | None = None, *drop: str) -> Shape:
    """A row that names a mail by `msg_key`."""

    def shape(ctx: Context, row: Row, values: Values) -> Values:
        values["msg_key"] = ctx.msg_key(row, row_id=row_id, sender=sender)
        return _drop(values, *drop)

    return shape


def _embedding(ctx: Context, row: Row, values: Values) -> Values:
    values["msg_key"] = ctx.msg_key(row, row_id="message_id")
    vector = row["embedding"]
    values["embedding"] = None if vector is None else pack(vector)
    values["dimensions"] = None if vector is None else len(vector)
    values["error_class"] = None
    return values


def _run(ctx: Context, row: Row, values: Values) -> Values:
    values["msg_key"] = ctx.msg_key(row, row_id="message_id", sender="from_addr")
    values["skip_reason"] = _code(row["skip_reason"])
    values["error_class"] = None
    return values


def _queued(ctx: Context, row: Row, values: Values) -> Values:
    values["msg_key"] = ctx.msg_key(row, row_id="message_id")
    values["error_class"] = None
    return values


def _alert(ctx: Context, row: Row, values: Values) -> Values:
    """An alert about a mail is told apart by the mail's key."""
    values["code"] = None
    values["recurrence_id"] = recurrence_id(row["recurrence_id"])
    for prefix in ("mail:", "invitation:"):
        start = f"{prefix}{row['account_id']}:"
        if row["account_id"] is None:
            break
        if row["dedupe_key"].startswith(start):
            if not ctx.people.has_account(row["_user"], row["account_id"]):
                # Of an account that was removed since. The column is readable,
                # so the old key, a mail's Message-ID, does not go into it.
                own = ctx.people.ring(row["_user"]).person_keys().current
                old = row["dedupe_key"][len(start):]
                values["dedupe_key"] = start + own.blind_hash(old, MSG_KEY).hex()
                break
            content, certain = ctx.keys.content(
                row["account_id"], row["dedupe_key"][len(start):], row["message_id"], None,
            )
            if not certain:
                ctx.uncertain[ctx.table] += 1
            key = ctx.hash(row["_user"], row["account_id"], content)
            values["dedupe_key"] = start + key.hex()
    return values


def _push(ctx: Context, row: Row, values: Values) -> Values:
    """What wakes a device is encrypted with the instance's key, what a
    notification is encrypted with is sealed with the person's."""
    values = _drop(values, "encrypted_content_key")
    for column in ("endpoint", "p256dh", "auth"):
        values[column] = None if row[column] is None else encrypt(row[column], ctx.instance_key)
    values["endpoint_hash"] = None if row["endpoint"] is None else endpoint_hash(row["endpoint"])
    ticket = ctx.source.server_secret(row["encrypted_relay_ticket"])
    values["encrypted_relay_ticket"] = None if ticket is None else encrypt(
        ticket, ctx.instance_key
    )
    key = ctx.source.server_secret(row["encrypted_content_key"])
    values["content_key"] = None if key is None else bytes.fromhex(key)
    return values


def _again(column: str) -> Shape:
    """A value of the instance's, encrypted with its new key."""

    def shape(ctx: Context, row: Row, values: Values) -> Values:
        plain = ctx.source.server_secret(row[column])
        assert plain is not None
        # Encrypted twice, one value gives two different rows of bytes.
        same = ctx.current is not None and _opens_to(ctx.current[column], ctx.instance_key, plain)
        values[column] = ctx.current[column] if same else encrypt(plain, ctx.instance_key)
        return values

    return shape


def _opens_to(stored: bytes, key: str, plain: str) -> bool:
    try:
        return decrypt(bytes(stored), key) == plain
    except EncryptionError:
        return False


def _secret(ctx: Context, row: Row, values: Values) -> Values:
    """A secret of the instance becomes one of each person whose rules use it."""
    values = _drop(values, "encrypted_value")
    values["id"] = uuid.uuid5(_SECRET_IDS, f"{row['_user']}/{row['name']}")
    values["value"] = ctx.source.server_secret(row["encrypted_value"])
    return values


def _chat_secret(ctx: Context, row: Row, values: Values) -> Values:
    values = _drop(values, "encrypted_value")
    values["value"] = ctx.source.server_secret(row["encrypted_value"])
    return values


# --- orders, assistant -------------------------------------------------------------------------


def _order(ctx: Context, row: Row, values: Values) -> Values:
    values = _drop(values, "merchant", "subject", "status", "summary_preview")
    values["headline"] = {
        "merchant": row["merchant"], "subject": row["subject"], "status": row["status"],
        "preview": row["summary_preview"],
    }
    return values


def _order_mail(ctx: Context, row: Row, values: Values) -> Values:
    values = _drop(values, "subject", "from_addr")
    values["msg_key"] = ctx.msg_key(row, row_id="message_id", sender="from_addr")
    values["snapshot"] = {"subject": row["subject"], "from": row["from_addr"]}
    return values


def _order_fact(ctx: Context, row: Row, values: Values) -> Values:
    values = _drop(values, "label", "value", "carrier", "value_norm")
    values["content"] = {"label": row["label"], "value": row["value"], "carrier": row["carrier"]}
    values["value_hash"] = row["value_norm"]
    return values


def _order_document(ctx: Context, row: Row, values: Values) -> Values:
    values = _drop(values, "sha256")
    values["msg_key"] = ctx.msg_key(row)
    values["content_digest"] = row["_content"]
    return _file_type(ctx, row, values)


def _order_file(ctx: Context, row: Row, values: Values) -> Values:
    return _file_type(ctx, row, _drop(values, "sha256"))


def _chat(ctx: Context, row: Row, values: Values) -> Values:
    values = _drop(values, "title", "preview")
    values["headline"] = {"title": row["title"], "preview": row["preview"]}
    # Where a chat was opened from; one that names nothing known was opened blank.
    if row["starter_kind"] not in STARTER_KINDS:
        values["starter_kind"] = "blank"
    return values


def _error_class_none(ctx: Context, row: Row, values: Values) -> Values:
    values["error_class"] = None
    return values


# --- the list ------------------------------------------------------------------------------------

_MAIL_OWNER = "JOIN account_owners o ON o.account_id = t.account_id"
_OF_ACCOUNT = (
    "SELECT {cols}, o.user_id AS _user, t.account_id AS _account FROM {table} t " + _MAIL_OWNER
)
# Of an account's owner, sealed with the person's own key alone.
_OF_ACCOUNT_OWNER = (
    "SELECT {cols}, o.user_id AS _user, NULL::uuid AS _account FROM {table} t " + _MAIL_OWNER
)
_MAILBOX = (
    "SELECT {cols}, o.user_id AS _user, t.account_id AS _account, "
    "CASE WHEN t.expunged_at IS NOT NULL AND NOT EXISTS (SELECT 1 FROM sync_queue q "
    "WHERE q.message_id = t.id AND q.action = 'delete' AND q.status IN ('failed', 'dead')) "
    "THEN t.expunged_at END AS _removed FROM {table} t " + _MAIL_OWNER
)
_ARCHIVE = (
    "SELECT {cols}, o.user_id AS _user, t.account_id AS _account, "
    "NULL::timestamptz AS _removed FROM {table} t " + _MAIL_OWNER
)
_OF_DAV = (
    "SELECT {cols}, o.user_id AS _user, t.account_id AS _account FROM {table} t "
    "JOIN dav_account_owners o ON o.dav_account_id = t.account_id"
)
_OWN = "SELECT {cols}, t.user_id AS _user, NULL::uuid AS _account FROM {table} t"
_OF_ORDER = (
    "SELECT {cols}, r.user_id AS _user, NULL::uuid AS _account FROM {table} t "
    "JOIN orders r ON r.id = t.order_id"
)
_OF_CHAT = (
    "SELECT {cols}, c.user_id AS _user, NULL::uuid AS _account FROM {table} t "
    "JOIN assistant_chats c ON c.id = t.chat_id"
)
_NOBODY = "SELECT {cols}, NULL::uuid AS _user, NULL::uuid AS _account FROM {table} t"

_GONE = "It is made again by the new version from what was moved."
_PASSING = "It only says what is going on at the moment; the new version writes it again."


def _moved(name: str, model: Any, query: str, why: str = "", **more: Any) -> Table:
    return Table(name, "moved", why or "Rows keep their ids.", model, query, **more)


TABLES: tuple[Table, ...] = (
    # People. `users` rows are written when the keys are made; their sealed
    # column follows in the copy (copying.py).
    Table("users", "moved", "Written before the keys; a person's own assistant key is sealed."),
    _moved("user_identities", m.UserIdentity, _OWN, key=("subject",)),
    _moved("access_key_events", m.AccessKeyEvent, _OWN),
    _moved("sign_ins", m.SignIn, _OWN, "A revoked sign-in stays revoked."),
    # The instance's own.
    _moved("settings", m.Setting, _NOBODY, key=("category",), replace=True),
    _moved(
        "provider_credentials", m.ProviderCredential, _NOBODY,
        "Encrypted again with the new instance key.",
        key=("provider",), replace=True, shape=_again("encrypted_key"),
    ),
    _moved(
        "vapid_keypair", m.VapidKeypair, _NOBODY,
        "The same signing key, so browsers that registered for notifications stay registered.",
        replace=True, shape=_again("encrypted_private_key"),
    ),
    _moved("queue_state", m.QueueState, _NOBODY, key=("name",), replace=True),
    _moved("usage_export_state", m.UsageExportState, _NOBODY, key=("name",), replace=True),
    _moved(
        "llm_usage", m.LlmUsage,
        "SELECT {cols}, t.user_id AS _user, NULL::uuid AS _account FROM {table} t",
    ),
    _moved("user_settings", m.UserSetting, _OWN, key=("user_id", "category")),
    # Mailboxes. `accounts` and `dav_accounts` get their keys as they are
    # written (copying.py).
    Table("accounts", "moved", "With new keys; host, user and password become one sealed value."),
    _moved("account_owners", m.AccountOwner, _OWN, key=("account_id",)),
    _moved("sync_state", m.SyncState, _OF_ACCOUNT, key=("account_id",), owner=True,
           shape=_without_error("last_error")),
    _moved("folders", m.Folder, _OF_ACCOUNT, "With the numbering the mail server gave them, "
           "so that nothing is copied from it again.", owner=True,
           shape=_without_error("sync_error")),
    _moved("messages", m.Message, _MAILBOX, "Rows keep their ids and the mail server's "
           "numbers. Subject, sender, recipients and first words become one sealed value.",
           owner=True, large=True, shape=_message),
    _moved(
        "attachments", m.Attachment,
        "SELECT {cols}, o.user_id AS _user, e.account_id AS _account, "
        "(t.content_id IS NOT NULL AND position('cid:' || btrim(t.content_id, '<>') IN "
        "coalesce(e.body_html, '')) > 0) AS _inline "
        "FROM {table} t JOIN messages e ON e.id = t.message_id "
        "JOIN account_owners o ON o.account_id = e.account_id",
        "Whether a picture belongs inside the text is told from the text referring to it.",
        owner=True, large=True, shape=_attachment,
    ),
    _moved("outbox", m.Outbox, _OF_ACCOUNT, "As it stands: what was sent stays sent, what "
           "waits is sent once.", owner=True, large=True, shape=_outbox),
    _moved(
        "outbox_attachments", m.OutboxAttachment,
        "SELECT {cols}, o.user_id AS _user, x.account_id AS _account FROM {table} t "
        "JOIN outbox x ON x.id = t.outbox_id "
        "JOIN account_owners o ON o.account_id = x.account_id",
        owner=True, large=True, shape=_file_meta,
    ),
    _moved("sync_notifications", m.SyncNotification, _OF_ACCOUNT, owner=True, shape=_refusal),
    # Calendars and contacts.
    Table("dav_accounts", "moved", "With new keys; address, user and password become one "
          "sealed value."),
    _moved("dav_account_owners", m.DavAccountOwner, _OWN, key=("dav_account_id",)),
    _moved("dav_collections", m.DavCollection, _OF_DAV, owner=True, shape=_collection),
    _moved("dav_objects", m.DavObject, _OF_DAV, "With the server's change markers, so that "
           "nothing is copied from it again.", owner=True, large=True, shape=_dav_object),
    _moved("dav_notifications", m.DavNotification, _OF_DAV, owner=True, shape=_refusal),
    # Preferences.
    _moved("account_prefs", m.AccountPrefs, _OF_ACCOUNT, key=("account_id",)),
    _moved(
        "folder_prefs", m.FolderPrefs,
        "SELECT {cols}, o.user_id AS _user, NULL::uuid AS _account, f.account_id AS account_id "
        "FROM {table} t JOIN folders f ON f.id = t.folder_id "
        "JOIN account_owners o ON o.account_id = f.account_id",
        key=("folder_id",),
    ),
    _moved("unified_views", m.UnifiedView, _OWN),
    _moved(
        "unified_view_folders", m.UnifiedViewFolder,
        "SELECT {cols}, v.user_id AS _user, NULL::uuid AS _account FROM {table} t "
        "JOIN unified_views v ON v.id = t.view_id",
        key=("view_id", "folder_id"),
    ),
    _moved("identities", m.Identity,
           _OF_ACCOUNT_OWNER),
    _moved("image_exceptions", m.ImageException,
           _OF_ACCOUNT_OWNER),
    _moved(
        "calendar_prefs", m.CalendarPrefs,
        "SELECT {cols}, o.user_id AS _user, NULL::uuid AS _account FROM {table} t "
        "JOIN dav_collections c ON c.id = t.collection_id "
        "JOIN dav_account_owners o ON o.dav_account_id = c.account_id",
        key=("collection_id",),
    ),
    _moved("calendar_links_revision", m.CalendarLinksRevision, _OWN, key=("user_id",)),
    # The archive: mail that exists nowhere else.
    _moved("glacier_messages", m.GlacierMessage, _ARCHIVE, "Every byte; the check compares "
           "them one by one.", large=True, shape=_archived),
    _moved(
        "glacier_attachments", m.GlacierAttachment,
        "SELECT {cols}, o.user_id AS _user, g.account_id AS _account, "
        "(t.content_id IS NOT NULL AND position('cid:' || btrim(t.content_id, '<>') IN "
        "coalesce(g.body_html, '')) > 0) AS _inline "
        "FROM {table} t JOIN glacier_messages g ON g.id = t.glacier_message_id "
        "JOIN account_owners o ON o.account_id = g.account_id",
        large=True, shape=_attachment,
    ),
    _moved("retention_entries", m.RetentionEntry, _OF_ACCOUNT, "The day a mail entered Trash "
           "or Junk, so that it is removed when it would have been.", key=("message_id",)),
    # What the server decided about mail.
    _moved("verdicts", m.Verdict, _OF_ACCOUNT, "So that no mail is judged again.",
           shape=_keyed("mail_id", "from_addr", "message_id_hdr")),
    _moved(
        "mail_tags", m.MailTag,
        "SELECT {cols}, o.user_id AS _user, NULL::uuid AS _account, "
        "coalesce(e.account_id, g.account_id) AS account_id FROM {table} t "
        "LEFT JOIN messages e ON e.id = t.mail_id LEFT JOIN glacier_messages g ON g.id = t.mail_id "
        "JOIN account_owners o ON o.account_id = coalesce(e.account_id, g.account_id)",
    ),
    _moved("pipeline_revisions", m.PipelineRevision, _OWN, "Every version of a person's rules.",
           key=("revision",)),
    _moved("pipeline_folder_state", m.PipelineFolderState, _OF_ACCOUNT, key=("folder_id",)),
    _moved("pipeline_runs", m.PipelineRun, _OF_ACCOUNT, "So that no mail is filed or checked "
           "again; a run that waited still waits.", shape=_run),
    _moved("message_embeddings", m.MessageEmbedding, _OF_ACCOUNT, "The vectors, one byte per "
           "dimension, so that the provider is not paid again.", large=True, shape=_embedding),
    _moved(
        "secrets", m.Secret,
        "SELECT {cols}, p.user_id AS _user, NULL::uuid AS _account FROM {table} t "
        "JOIN unnest($1::text[], $2::uuid[]) AS p(name, user_id) ON p.name = t.name",
        "A secret of the instance goes to each person whose rules name it, else to the owner.",
        shape=_secret,
    ),
    _moved("webhook_deliveries", m.WebhookDelivery, _OF_ACCOUNT, "So that nothing is "
           "delivered a second time.", shape=_queued),
    # Sending.
    _moved("pending_sends", m.PendingSend, _OF_ACCOUNT, "A send in its undo window goes out "
           "when the window ends.", large=True, shape=_pending_send),
    _moved(
        "pending_send_attachments", m.PendingSendAttachment,
        "SELECT {cols}, o.user_id AS _user, p.account_id AS _account FROM {table} t "
        "JOIN pending_sends p ON p.id = t.pending_send_id "
        "JOIN account_owners o ON o.account_id = p.account_id",
        large=True, shape=_file_meta,
    ),
    _moved("outbox_submissions", m.OutboxSubmission, _OWN, key=("idempotency_key",)),
    # Alerts and devices.
    _moved(
        "alerts", m.Alert,
        "SELECT {cols}, t.user_id AS _user, NULL::uuid AS _account FROM {table} t "
        "WHERE t.user_id IS NOT NULL",
        "Delivered or not, as it stands: what was shown is not shown again. An alert for "
        "whoever runs the server is raised again if its cause lasts.",
        shape=_alert,
    ),
    _moved("push_subscriptions", m.PushSubscription, _OWN, "Each device's notification "
           "switches.", shape=_push),
    # Calendar.
    _moved("calendar_intake", m.CalendarIntake, _OF_ACCOUNT, "So that no invitation is "
           "imported again.", shape=_intake),
    _moved(
        "calendar_replies", m.CalendarReply,
        "SELECT {cols}, coalesce(d.user_id, i.user_id) AS _user, NULL::uuid AS _account "
        "FROM {table} t LEFT JOIN dav_objects b ON b.id = t.object_id "
        "LEFT JOIN dav_account_owners d ON d.dav_account_id = b.account_id "
        "LEFT JOIN identities n ON n.id = t.identity_id "
        "LEFT JOIN account_owners i ON i.account_id = n.account_id "
        "WHERE coalesce(d.user_id, i.user_id) IS NOT NULL",
        shape=_dated,
    ),
    _moved("calendar_event_sources", m.CalendarEventSource, _OF_ACCOUNT, key=("object_id",),
           shape=_intake),
    _moved("invitation_set_aside", m.InvitationSetAside, _OWN, key=("user_id", "item"),
           shape=_set_aside),
    # Orders.
    _moved("orders", m.Order, _OWN, shape=_order),
    _moved("order_files", m.OrderFile, _OWN, large=True, shape=_order_file),
    _moved(
        "order_documents", m.OrderDocument,
        "SELECT {cols}, r.user_id AS _user, t.account_id AS _account, "
        "coalesce(f.data, a.data, g.data) AS _content FROM {table} t "
        "JOIN orders r ON r.id = t.order_id LEFT JOIN order_files f ON f.id = t.file_id "
        "LEFT JOIN attachments a ON a.id = t.attachment_id "
        "LEFT JOIN glacier_attachments g ON g.source_attachment_id = t.attachment_id",
        "The text read out of each document, so that nothing is read again.",
        large=True, shape=_order_document,
    ),
    _moved("order_facts", m.OrderFact, _OF_ORDER, shape=_order_fact),
    _moved(
        "order_mails", m.OrderMail,
        "SELECT {cols}, r.user_id AS _user, t.account_id AS _account FROM {table} t "
        "JOIN orders r ON r.id = t.order_id",
        shape=_order_mail,
    ),
    _moved(
        "order_jobs", m.OrderJob,
        "SELECT {cols}, coalesce(o.user_id, r.user_id, f.user_id) AS _user, "
        "t.account_id AS _account FROM {table} t "
        "LEFT JOIN account_owners o ON o.account_id = t.account_id "
        "LEFT JOIN orders r ON r.id = t.order_id LEFT JOIN order_files f ON f.id = t.file_id "
        "WHERE coalesce(o.user_id, r.user_id, f.user_id) IS NOT NULL",
        "So that no mail is sorted into an order again.", shape=_queued,
    ),
    # The assistant.
    _moved("assistant_chats", m.AssistantChat, _OWN, shape=_chat),
    _moved("assistant_runs", m.AssistantRun, _OF_CHAT, shape=_error_class_none),
    _moved("assistant_items", m.AssistantItem, _OF_CHAT),
    _moved("assistant_model_messages", m.AssistantModelMessage, _OF_CHAT),
    _moved("assistant_secrets", m.AssistantSecret, _OF_CHAT, shape=_chat_secret),
    _moved("assistant_attachments", m.AssistantAttachment, _OF_CHAT, large=True,
           shape=_file_type),
    _moved("assistant_notes", m.AssistantNotes, _OWN, key=("user_id",)),
    # Made again.
    Table("correspondents", "rebuilt", "The people somebody wrote to are read from their "
          "mail into their search file."),
    Table("correspondent_cursors", "rebuilt", "How far that reading has come."),
    # Left behind.
    Table("sync_queue", "left", "Changes waiting for the mail server. The run refuses to "
          "start while one waits; finished ones are history."),
    Table("dav_sync_queue", "left", "The same for calendars and contacts."),
    Table("sync_audit", "left", "PostIMAP's own log of what it did, kept for a few days."),
    Table("sign_in_probes", "left", "Tests of a password before an account was added; "
          "each lives for minutes."),
    Table("circuit_breakers", "left", _PASSING),
    Table("message_action_submissions", "left", "Remembers for a short while which request "
          "a device already made. Devices are set up anew and repeat none."),
    Table("postimap_info", "left", "Names the version of the old schema."),
    Table("alembic_version", "left", "Names the version of the old schema."),
    Table("kysely_migration", "left", "Names the version of the old schema."),
    Table("kysely_migration_lock", "left", "Belongs to the old schema's migrations."),
)

BY_NAME = {table.name: table for table in TABLES}

# What the new schema has and the old one had not, and how it starts.
NEW_ONLY = {
    "key_holders": "made with the keys",
    "person_keys": "made with the keys",
    "account_keys": "made with each account",
    "openers": "the Mail Key, the agent key, and the way in the server holds for others",
    "device_sessions": "the agent key's; every device sets itself up",
    "device_approvals": "empty",
    "unlock_history": "what this run did",
    "provider_agreements": "everybody's yes to the AI providers that are in use already",
    "journal": "empty: everything moved counts as copied long ago, nothing as new",
    "journal_cursors": "empty: every reader starts at the journal's beginning, which is empty",
    "journal_floors": "empty",
    "folder_replays": "empty",
}


async def secret_owners(source: Source, owner_id: uuid.UUID) -> tuple[list[str], list[uuid.UUID]]:
    """Which people each secret of the instance goes to: those whose current
    rules name it, else the owner."""
    names = [row["name"] for row in await source.all("SELECT name FROM secrets")]
    current = await source.all(
        "SELECT DISTINCT ON (user_id) user_id, document::text AS document "
        "FROM pipeline_revisions ORDER BY user_id, revision DESC"
    )
    pairs: list[tuple[str, uuid.UUID]] = []
    for name in names:
        users = [row["user_id"] for row in current if f"secret:{name}" in row["document"]]
        pairs += [(name, user) for user in users or [owner_id]]
    return [name for name, _ in pairs], [user for _, user in pairs]

"""
Insert and read single rows in pg tests, sealed as the server would find them.

`insert_row` stands in for PostIMAP on the mirrored tables and for the server
on its own ones: content is sealed with the key of the row's account, the
person's own columns with the owner's (or `user_id`'s), and hashes and digests
are filled in. `read_row` opens what it reads. Both work with nobody's keys
bound; the keys are the ones `sealed_pg.TEST_KEYS` holds.

How content is stored lives here and nowhere else in the tests. A mail is
seeded by naming its parts -- `subject=`, `from_addr=`, `to_addrs=` -- and the
sealed envelope and `msg_key` are made from them, and so is a message to send;
an account by `name=` with the optional `imap_host=`, `imap_user=` and so on. An
account belongs to its `key_holder_id`, the owner unless a test names another
person.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import Row, Table, insert, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.auth.principal import OWNER_USER_ID
from mail_verdict.database.models import (
    Account,
    AccountOwner,
    AccountPrefs,
    Attachment,
    Base,
    DavAccount,
    DavAccountOwner,
    DavObject,
    Folder,
    GlacierAttachment,
    GlacierMessage,
    KeyHolder,
    Message,
    Outbox,
    PendingSend,
    SyncNotification,
)
from mail_verdict.seal.codec import msg_key_content
from mail_verdict.seal.keys import unsealed
from tests.helpers.sealed_pg import TEST_KEYS

_MSG_KEY = "message.msg_key"
_ENVELOPE = {
    "subject": "subject", "from_addr": "from", "to_addrs": "to", "cc_addrs": "cc",
    "bcc_addrs": "bcc", "reply_to": "reply_to", "snippet": "snippet", "names": "names",
}
_DRAFT = {
    "from_addr": "from", "to_addrs": "to", "cc_addrs": "cc", "bcc_addrs": "bcc",
    "subject": "subject", "body_text": "body_text", "body_html": "body_html",
    "in_reply_to": "in_reply_to", "msg_references": "references",
}
_DAV_ENVELOPE = ("uid", "summary", "tz", "organizer", "attendees", "emails")
_SNIPPET_LENGTH = 200


async def insert_row(session: AsyncSession, model: type[Base], /, **values: Any) -> Any:
    """Insert one row of `model` on `session`; keyword names are column names,
    or the parts of a sealed envelope or connection. Returns its primary key.

    Values go in as Python values: lists and dicts for JSON columns, datetimes
    with a time zone, bytes for bytea. A column not named is left to the
    database default, except where the model carries a Python-side default.

    Returns the new row's id when the table has an `id` column, else None."""
    person: uuid.UUID = values.get("user_id") or OWNER_USER_ID
    if model in (Account, DavAccount):
        person = values.setdefault("key_holder_id", person)
        await _hold_keys(session, person)
        _seal_connection(model, values)
        account_id = values.setdefault("id", uuid.uuid4())
        TEST_KEYS.account_key(account_id)
    else:
        account_id = await _account_of(session, model, values)
        if "user_id" in model.__mapper__.columns:
            values.setdefault("user_id", person)
    with unsealed(TEST_KEYS.seeding_ring(person), account_id):
        if model in (Message, GlacierMessage):
            _fold_mail(
                values, TEST_KEYS.account_key(account_id) if account_id else None,
                archived=model is GlacierMessage,
            )
        elif model is DavObject:
            _fold_dav_object(values)
        elif model in (Outbox, PendingSend):
            _fold_draft(values)
        elif model is SyncNotification and values.get("error") is not None:
            values.setdefault("error_class", "server_refused")
        elif isinstance(named := values.get("msg_key"), str):
            assert account_id is not None
            values["msg_key"] = msg_key_named(account_id, named)
        table = model.__table__
        assert isinstance(table, Table)
        if account_id is not None:
            TEST_KEYS.account_key(account_id)
        # The mapped names, so that `references` is written as msg_references.
        columns = {model.__mapper__.columns[name]: value for name, value in values.items()}
        statement = insert(table).values(columns)
        new_id: Any = None
        if "id" in table.c:
            new_id = (await session.execute(statement.returning(table.c.id))).scalar_one()
        else:
            await session.execute(statement)
    if model is Account:
        await set_owner(session, account_id, person)
    elif model is DavAccount:
        await set_owner(session, account_id, person, DavAccountOwner)
    return new_id


async def insert_mails(session: AsyncSession, rows: list[dict[str, Any]]) -> None:
    """Insert many mails of one account in one statement, each named by its
    parts as for `insert_row`. All rows name the same columns."""
    account_id = rows[0]["account_id"]
    key = TEST_KEYS.account_key(account_id)
    folded = [dict(row) for row in rows]
    for values in folded:
        _fold_mail(values, key)
    with unsealed(TEST_KEYS.seeding_ring(OWNER_USER_ID), account_id):
        await session.execute(insert(Message.__table__), folded)


async def read_row(
    session: AsyncSession, model: type[Base], row_id: Any, *columns: str,
    user_id: uuid.UUID = OWNER_USER_ID,
) -> Row[Any]:
    """Select `columns` of the one row of `model` whose id is `row_id`, opened.

    Columns of the person's own open with the keys of `user_id`.

    Returns the result Row: read a column by attribute (`row.envelope`), by
    position, or through `row._mapping["envelope"]`. Raises when the id
    matches no row or more than one.
    """
    table = model.__table__
    with unsealed(TEST_KEYS.seeding_ring(user_id)):
        result = await session.execute(
            select(*(model.__mapper__.columns[name] for name in columns)).where(
                table.c.id == row_id
            ),
        )
        return result.one()


async def set_owner(
    session: AsyncSession, account_id: uuid.UUID, user_id: uuid.UUID = OWNER_USER_ID,
    model: type[AccountOwner] | type[DavAccountOwner] = AccountOwner,
) -> None:
    """Make `user_id` the owner of a seeded mail or DAV account."""
    column = "account_id" if model is AccountOwner else "dav_account_id"
    await session.execute(
        pg_insert(model)
        .values(**{column: account_id, "user_id": user_id})
        .on_conflict_do_update(index_elements=[column], set_={"user_id": user_id})
    )


def msg_key_named(account_id: uuid.UUID, name: str) -> bytes:
    """The key `insert_row` gives a row whose `msg_key` a test names in text."""
    return TEST_KEYS.account_key(account_id).blind_hash(name, _MSG_KEY)


async def _hold_keys(session: AsyncSession, person: uuid.UUID) -> None:
    """The person's row in PostIMAP's list of key holders."""
    await session.execute(
        pg_insert(KeyHolder)
        .values(id=person, generation=1, key_id=person.hex)
        .on_conflict_do_nothing()
    )


async def _account_of(
    session: AsyncSession, model: type[Base], values: dict[str, Any],
) -> uuid.UUID | None:
    """The account whose key a row is sealed with: its own `account_id`, or
    that of the message an attachment belongs to."""
    if model is Attachment:
        found = await session.scalar(
            select(Message.account_id).where(Message.id == values.get("message_id"))
        )
    elif model is GlacierAttachment:
        found = await session.scalar(
            select(GlacierMessage.account_id).where(
                GlacierMessage.id == values.get("glacier_message_id")
            )
        )
    else:
        found = values.get("account_id") or values.get("dav_account_id")
        if found is None and "account_id" in model.__mapper__.columns:
            found = await _account_named_by(session, values)
            if found is not None:
                values["account_id"] = found
    return found


async def _account_named_by(
    session: AsyncSession, values: dict[str, Any],
) -> uuid.UUID | None:
    """The account of the folder or message a row of the server's is about."""
    if (folder_id := values.get("folder_id")) is not None:
        found = await session.scalar(select(Folder.account_id).where(Folder.id == folder_id))
        return found or await session.scalar(
            select(AccountPrefs.account_id).where(AccountPrefs.glacier_folder_id == folder_id)
        )
    if (mail_id := values.get("mail_id") or values.get("message_id")) is not None:
        for model in (Message, GlacierMessage):
            found = await session.scalar(select(model.account_id).where(model.id == mail_id))
            if found is not None:
                return found
    return None


def _seal_connection(model: type[Base], values: dict[str, Any]) -> None:
    """Gather `imap_*`/`smtp_*` (or `url`, `username`, `password`) into the
    one sealed `connection`."""
    if "connection" in values:
        return
    if model is DavAccount:
        values["connection"] = {
            "url": values.pop("url", "https://dav.example.com"),
            "username": values.pop("username", "user@example.com"),
            "password": values.pop("password", "pw"),
        }
        return
    values["connection"] = {
        "imap": {
            "host": values.pop("imap_host", "imap.example.com"),
            "port": values.pop("imap_port", 993),
            "user": values.pop("imap_user", "user@example.com"),
            "password": values.pop("imap_password", "pw"),
        },
        "smtp": None if (host := values.pop("smtp_host", None)) is None else {
            "host": host,
            "port": values.pop("smtp_port", 587),
            "user": values.pop("smtp_user", "user@example.com"),
            "password": values.pop("smtp_password", "pw"),
        },
    }


def _fold_mail(values: dict[str, Any], key: Any, *, archived: bool = False) -> None:
    """Make a mail's envelope and key from the parts a test named. One whose
    arrival it does not name arrived when it was written."""
    if values.get("received_at") is not None and not archived:
        values.setdefault("arrived_at", values["received_at"])
    parts = {field: values.pop(name, None) for name, field in _ENVELOPE.items()}
    if "envelope" not in values:
        for name in ("to", "cc", "bcc"):
            parts[name] = parts[name] or []
        if parts["snippet"] is None and values.get("body_text"):
            parts["snippet"] = " ".join(values["body_text"].split())[:_SNIPPET_LENGTH]
        values["envelope"] = parts
    if "references" in values:
        values["msg_references"] = values.pop("references")
    named = values.get("msg_key")
    if named is None or isinstance(named, str):
        # A key given as text stands for "this message's own": only that two
        # texts differ matters to the test.
        content = named.encode() if named else msg_key_content(
            values.get("message_id"), values["envelope"].get("from"),
            values["envelope"].get("subject"), values.get("received_at"),
            values.get("size_bytes"),
        )
        values["msg_key"] = key.blind_hash(content, _MSG_KEY)


def _fold_draft(values: dict[str, Any]) -> None:
    """Make a message to send from the parts a test named."""
    if "draft" in values:
        return
    parts = {field: values.pop(name, None) for name, field in _DRAFT.items()}
    if any(part is not None for part in parts.values()):
        values["draft"] = {
            **parts, **{name: parts[name] or [] for name in ("to", "cc", "bcc", "references")},
        }


def _fold_dav_object(values: dict[str, Any]) -> None:
    """Make a DAV object's envelope from the parts a test named."""
    parts = {name: values.pop(name, None) for name in _DAV_ENVELOPE}
    if parts["uid"] is not None:
        key = TEST_KEYS.account_key(values["account_id"])
        values.setdefault("uid_hash", key.blind_hash(parts["uid"], "dav_object.uid"))
    if "envelope" not in values:
        values["envelope"] = parts


async def server_removed(session: AsyncSession, account_id: uuid.UUID) -> None:
    """The mail server has carried out every removal asked for on the account,
    as PostIMAP records it."""
    await session.execute(
        text(
            "UPDATE messages SET removed_at = now() "
            "WHERE account_id = :a AND expunged_at IS NOT NULL AND removed_at IS NULL"
        ),
        {"a": account_id},
    )

"""
The contract's write SQL -- every INSERT/UPDATE MailVerdict issues against
a PostIMAP-owned table lives here and only here.

Each function is close to literally the contract's own worked example.
Callers (api/, rules/, spam/) never construct this SQL themselves.
"""

from __future__ import annotations

import copy
import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import (
    LargeBinary,
    ScalarSelect,
    any_,
    delete,
    insert,
    literal,
    or_,
    select,
    text,
    type_coerce,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import (
    Account,
    DavAccount,
    DavCollection,
    DavNotification,
    DavObject,
    Folder,
    Message,
    Outbox,
    OutboxAttachment,
    PendingSend,
    PendingSendAttachment,
    SignInProbe,
    SyncNotification,
)
from mail_verdict.seal.keys import sealing_for

if TYPE_CHECKING:
    from mail_verdict.seal.keeper import NewAccount, NewProbe

# Notifications about a message that did go out: some of its recipients were
# refused, or its copy did not reach the Sent folder. They say nothing about
# whether the mirror matches the server.
WENT_OUT_ACTIONS = ("recipients", "sent_copy")


async def create_account(
    session: AsyncSession,
    keys: NewAccount,
    *,
    owner: uuid.UUID,
    name: str,
    imap_host: str,
    imap_port: int,
    imap_user: str,
    imap_password: str,
    smtp_host: str | None = None,
    smtp_port: int | None = None,
    smtp_user: str | None = None,
    smtp_password: str | None = None,
    is_active: bool = True,
) -> Account:
    """
    Insert a new account and its keys. Runs inside `with keys.unsealed():`.

    PostIMAP detects the insert via postimap_events and starts syncing
    without a restart.

    Args:
        session: Active AsyncSession (caller commits)
        keys: What `KeyService.new_account` made for it
        owner: Whose keys open it
        name: What the account is called
        imap_host: IMAP server hostname
        imap_port: IMAP server port
        imap_user: IMAP login username
        imap_password: IMAP password
        smtp_host: SMTP server hostname, optional (required for sending)
        smtp_port: SMTP server port, optional
        smtp_user: SMTP login username, optional
        smtp_password: SMTP password, optional
        is_active: Whether PostIMAP should sync this account

    Returns:
        The inserted Account row (flushed, not yet committed)
    """
    account = Account(
        id=keys.account_id,
        key_holder_id=owner,
        name=name,
        connection={
            "imap": _server(imap_host, imap_port, imap_user, imap_password),
            "smtp": _server(smtp_host, smtp_port, smtp_user, smtp_password) if smtp_host else None,
        },
        is_active=is_active,
    )
    session.add(account)
    await session.flush()
    session.add_all(keys.rows)
    await session.flush()
    await session.refresh(account)
    return account


def _server(
    host: str | None, port: int | None, user: str | None, password: str | None,
) -> dict[str, Any]:
    return {"host": host, "port": port, "user": user, "password": password}


async def update_account(
    session: AsyncSession,
    account_id: uuid.UUID,
    **fields: Any,
) -> None:
    """
    Update an account's name, connection or is_active; what has the value
    asked for already is not written.

    Args:
        session: Active AsyncSession (caller commits)
        account_id: Account to update
        **fields: name, is_active, and any part of the connection as
            imap_host, imap_user, smtp_password and so on
    """
    account = await session.get_one(Account, account_id, with_for_update=True)
    connection = copy.deepcopy(account.connection)
    for field, value in fields.items():
        half, _, part = field.partition("_")
        if half in ("imap", "smtp"):
            server = connection[half] or _server(None, None, None, None)
            connection[half] = {**server, part: value}
    if connection["smtp"] is not None and not connection["smtp"]["host"]:
        connection["smtp"] = None
    wanted = {k: v for k, v in fields.items() if k in ("name", "is_active")}
    wanted["connection"] = connection
    with sealing_for(account_id):
        for field, value in wanted.items():
            if getattr(account, field) != value:
                setattr(account, field, value)
        await session.flush()


async def switch_accounts(
    session: AsyncSession, account_ids: Sequence[uuid.UUID], *, on: bool,
) -> None:
    """Have PostIMAP sync these mail and DAV accounts, or stop. It needs
    nobody's keys.

    Args:
        session: Active AsyncSession (caller commits)
        account_ids: Ids of either kind; one that is gone is passed over
        on: Whether they are synced from now on
    """
    for model in (Account, DavAccount):
        await session.execute(
            update(model).where(model.id.in_(account_ids)).values(is_active=on)
            .execution_options(synchronize_session=False)
        )


async def delete_account(session: AsyncSession, account_id: uuid.UUID) -> None:
    """
    Permanently delete an account and its entire mirrored mailbox.

    Available from PostIMAP service_version 1.0.1 onward -- gate the call
    site on postimap.contract.supports_account_delete() first, since an
    older PostIMAP has no DELETE grant on accounts and this fails with
    permission denied rather than a friendly error.

    Irreversible: folders, messages, attachments, sync_state, sync_audit,
    sync_queue and outbox all cascade via ON DELETE CASCADE against this
    row -- there is nothing else to delete. Nothing on the IMAP server
    itself is touched; re-adding the account re-syncs it from scratch.

    Args:
        session: Active AsyncSession (caller commits)
        account_id: Account to delete
    """
    await session.execute(delete(Account).where(Account.id == account_id))


async def force_reconnect(db: DatabaseConnection, account_id: uuid.UUID) -> None:
    """
    Bounce an account's sync connection by toggling is_active off then on.

    A credential rewritten on an account that is already running is not
    re-encrypted, and not used to reconnect, until that account restarts.
    Call this after updating imap_password/smtp_password on an account
    that was active, or the user sees no error and nothing changes --
    which reads as the app silently ignoring the new password. The two
    phases are separate committed transactions (not one UPDATE toggling
    back and forth) so PostIMAP actually observes both transitions.

    Args:
        db: Database connection (each phase gets its own committed session)
        account_id: Account to bounce
    """
    async with db.session() as session:
        await session.execute(
            update(Account).where(Account.id == account_id).values(is_active=False)
        )
    async with db.session() as session:
        await session.execute(
            update(Account).where(Account.id == account_id).values(is_active=True)
        )


async def force_reconnect_dav_account(db: DatabaseConnection, dav_account_id: uuid.UUID) -> None:
    """
    Bounce a DAV account's sync connection by toggling is_active off then
    on.

    A credential rewritten on an account that is already running is not
    re-encrypted, and not used to reconnect, until that account restarts.
    Call this after updating password on a DAV account that was active,
    or the user sees no error and nothing changes -- which reads as the
    app silently ignoring the corrected password. The two phases are
    separate committed transactions (not one UPDATE toggling back and
    forth) so PostIMAP actually observes both transitions.

    Args:
        db: Database connection (each phase gets its own committed session)
        dav_account_id: DAV account to bounce
    """
    async with db.session() as session:
        await session.execute(
            update(DavAccount).where(DavAccount.id == dav_account_id).values(is_active=False)
        )
    async with db.session() as session:
        await session.execute(
            update(DavAccount).where(DavAccount.id == dav_account_id).values(is_active=True)
        )


# --- Sign-in probes -----------------------------------------------------
#
# Available from PostIMAP service_version 1.13.0 onward -- gate the call
# site on postimap.contract.supports_sign_in_probe() first: the table does
# not exist before it. Reading a probe's result is postimap/probes.py.

async def create_sign_in_probe(
    session: AsyncSession,
    probe: NewProbe,
    *,
    imap: tuple[str, int, str, str] | None = None,
    smtp: tuple[str, int, str, str] | None = None,
    dav: tuple[str, str, str] | None = None,
) -> None:
    """
    Insert a sign_in_probes row asking PostIMAP to sign in with these
    credentials, without creating an account. The request is sealed with the
    probe's own key.

    Args:
        session: Active AsyncSession (caller commits; PostIMAP sees the row
            only then)
        probe: The row's id and key (`KeyService.new_probe`)
        imap: (host, port, user, password) of the incoming server
        smtp: (host, port, user, password) of the outgoing server
        dav: (url, username, password) of a CalDAV/CardDAV server
    """
    if imap is None and smtp is None and dav is None:
        raise ValueError("a sign-in probe needs at least one half")
    server = ("host", "port", "user", "password")
    with probe.unsealed():
        await session.execute(insert(SignInProbe).values(**probe.columns, request={
            "imap": dict(zip(server, imap, strict=True)) if imap else None,
            "smtp": dict(zip(server, smtp, strict=True)) if smtp else None,
            "dav": dict(zip(("url", "username", "password"), dav, strict=True)) if dav else None,
        }))


async def delete_sign_in_probe(session: AsyncSession, probe_id: uuid.UUID) -> None:
    """
    Delete a sign-in probe once its result is read, or given up on. A row
    PostIMAP never claimed still holds its passwords until this, or
    PostIMAP's retention, removes it.

    Args:
        session: Active AsyncSession (caller commits)
        probe_id: The probe
    """
    await session.execute(text("DELETE FROM sign_in_probes WHERE id = :id"), {"id": probe_id})


async def set_flags(
    session: AsyncSession,
    message_id: uuid.UUID,
    **flags: bool,
) -> int:
    """
    Update one or more IMAP-mapped flags on a message.

    Args:
        session: Active AsyncSession (caller commits)
        message_id: Message to update
        **flags: Any of is_seen, is_flagged, is_answered, is_draft, is_deleted

    Returns:
        The number of rows actually updated (0 or 1) -- a caller reporting
        success on a write that touched nothing is the same "recorded as
        having worked" bug the pipeline's guarded effects exist to avoid.
    """
    if not flags:
        return 0
    result = await session.execute(
        update(Message).where(Message.id == message_id).values(**flags)
    )
    return result.rowcount or 0  # type: ignore[attr-defined]


async def move_message(
    session: AsyncSession,
    message_id: uuid.UUID,
    target_folder_id: uuid.UUID,
) -> int:
    """
    Move a message to a different folder.

    Setting imap_uid to NULL alongside the new folder_id is what makes this
    optimistic: PostIMAP writes the real UID back once the IMAP MOVE
    succeeds, and NULL never collides with another pending move under the
    UNIQUE(folder_id, imap_uid) constraint -- no sentinel value needed.
    imap_uid IS NULL is itself the "move pending" signal, surfaced in the
    API as pending_sync.

    A message already in target_folder_id is left untouched rather than
    clearing imap_uid for a folder change that will never happen -- without
    this, marking mail already in Junk as spam again (or the same shape for
    archive/trash/not_spam/an explicit move onto the current folder) writes
    imap_uid=NULL with folder_id unchanged, PostIMAP's move trigger only
    enqueues a sync when folder_id actually changed so nothing ever clears
    it, and the row spins as pending_sync forever.

    Args:
        session: Active AsyncSession (caller commits)
        message_id: Message to move
        target_folder_id: Destination folder

    Returns:
        The number of rows actually updated -- 0 either if the message is
        gone or if it was already in target_folder_id (a no-op, not a
        failure)
    """
    result = await session.execute(
        update(Message)
        .where(Message.id == message_id, Message.folder_id != target_folder_id)
        .values(folder_id=target_folder_id, imap_uid=None)
    )
    return result.rowcount or 0  # type: ignore[attr-defined]


async def move_to_trash(
    session: AsyncSession,
    message_id: uuid.UUID,
    trash_folder_id: uuid.UUID,
) -> int:
    """
    Move a message to the trash folder -- the default UI "delete".

    Distinct from expunge(): this is reversible, the message row and its
    IMAP presence both survive, just relocated.

    Args:
        session: Active AsyncSession (caller commits)
        message_id: Message to trash
        trash_folder_id: The account's trash-special-use folder

    Returns:
        The number of rows actually updated (0 or 1)
    """
    return await move_message(session, message_id, trash_folder_id)


async def expunge(session: AsyncSession, message_id: uuid.UUID) -> int:
    """
    Permanently remove a message -- enqueues an IMAP EXPUNGE.

    The row survives in Postgres (for audit/undo) with expunged_at set; it
    drops out of folder counts immediately. Distinct from the is_deleted
    \\Deleted flag, which only marks a message for deletion without
    removing it.

    Args:
        session: Active AsyncSession (caller commits)
        message_id: Message to expunge

    Returns:
        The number of rows actually updated (0 or 1)
    """
    result = await session.execute(
        update(Message).where(Message.id == message_id).values(expunged_at=text("now()"))
    )
    return result.rowcount or 0  # type: ignore[attr-defined]


async def set_flags_bulk(
    session: AsyncSession,
    message_ids: list[uuid.UUID],
    *,
    expected_folder_id: uuid.UUID | None = None,
    **flags: bool,
) -> int:
    """
    Update one or more IMAP-mapped flags on many messages at once.

    Same contract columns as set_flags(), batched into a single UPDATE
    matched with `= ANY(:ids)` rather than an `IN (...)` list -- an IN
    clause binds one parameter per id, and asyncpg refuses a statement
    over 32767 parameters; ANY binds the whole id list as a single array
    parameter, so this scales to any folder size.

    Also filtered to rows where at least one named flag actually differs
    from its requested value -- without this, re-marking an already-read
    folder read reports every row as affected, and `affected_count` is
    user-facing (the bulk-action toast). PostIMAP's own triggers already
    gate the queue insert and the NOTIFY on `OLD IS DISTINCT FROM NEW`, so
    this guard only changes what is reported, not what would otherwise be
    written unsafely.

    Args:
        session: Active AsyncSession (caller commits)
        message_ids: Messages to update
        expected_folder_id: Only update messages still live in this folder --
            for a write that was decided on while looking at that folder and
            may arrive long after (a client's queued action)
        **flags: Any of is_seen, is_flagged, is_answered, is_draft, is_deleted

    Returns:
        The number of rows actually updated -- may be fewer than
        `len(message_ids)` if some had already been expunged, no longer
        matched, or already carried every named flag at its requested value.
    """
    if not flags or not message_ids:
        return 0
    actually_different = or_(
        *(getattr(Message, column).is_not(value) for column, value in flags.items())
    )
    stmt = update(Message).where(
        Message.id == any_(message_ids), actually_different,  # type: ignore[arg-type]
    )
    if expected_folder_id is not None:
        stmt = stmt.where(Message.folder_id == expected_folder_id, Message.expunged_at.is_(None))
    result = await session.execute(stmt.values(**flags))
    return result.rowcount or 0  # type: ignore[attr-defined]


async def mark_seen_if_live(
    session: AsyncSession,
    message_ids: list[uuid.UUID],
    *,
    in_folder_id: uuid.UUID | None = None,
) -> int:
    """
    Mark messages read, skipping any already read or already expunged.

    For writes nobody asked for in the moment (filing/read_state.py): a
    flag stored against an expunged row reaches a server that no longer
    holds the message, dead-letters, and surfaces as a write-failure
    notification about mail the user never touched.

    Args:
        session: Active AsyncSession (caller commits)
        message_ids: Messages to mark read
        in_folder_id: Only messages still in this folder -- a reaction to a
            message landing somewhere must not reach it once it has left
            again (an undo moving it back and marking it unread)

    Returns:
        The number of rows actually updated
    """
    if not message_ids:
        return 0
    stmt = update(Message).where(
        Message.id == any_(message_ids),  # type: ignore[arg-type]
        Message.expunged_at.is_(None),
        Message.is_seen.is_(False),
    )
    if in_folder_id is not None:
        stmt = stmt.where(Message.folder_id == in_folder_id)
    result = await session.execute(stmt.values(is_seen=True))
    return result.rowcount or 0  # type: ignore[attr-defined]


async def move_message_bulk(
    session: AsyncSession,
    message_ids: list[uuid.UUID],
    target_folder_id: uuid.UUID,
) -> int:
    """
    Move many messages to a different folder at once.

    Same optimistic folder_id + imap_uid=NULL shape as move_message(),
    batched into a single UPDATE matched with `= ANY(:ids)` -- see
    set_flags_bulk() for why this is not an IN (...) list.

    Args:
        session: Active AsyncSession (caller commits)
        message_ids: Messages to move
        target_folder_id: Destination folder

    Returns:
        The number of rows actually updated -- may be fewer than
        `len(message_ids)`, since a message already in target_folder_id is
        left untouched rather than clearing imap_uid for nothing (see
        move_message())
    """
    if not message_ids:
        return 0
    result = await session.execute(
        update(Message)
        .where(
            Message.id == any_(message_ids),  # type: ignore[arg-type]
            Message.folder_id != target_folder_id,
        )
        .values(folder_id=target_folder_id, imap_uid=None)
    )
    return result.rowcount or 0  # type: ignore[attr-defined]


async def move_messages_from(
    session: AsyncSession,
    message_ids: list[uuid.UUID],
    source_folder_id: uuid.UUID,
    target_folder_id: uuid.UUID,
) -> list[uuid.UUID]:
    """
    Move messages to a folder, only those still live in `source_folder_id`.

    For a move decided on while looking at the source folder that may be
    applied long after (a client's queued action, an undo): a message
    filed elsewhere, or expunged, in the meantime is left alone rather than
    pulled back. Same optimistic folder_id + imap_uid=NULL shape as
    move_message_bulk().

    Args:
        session: Active AsyncSession (caller commits)
        message_ids: Messages to move
        source_folder_id: The folder each must still be in
        target_folder_id: Destination folder

    Returns:
        The ids actually moved. A source equal to the target moves nothing.
    """
    if not message_ids or source_folder_id == target_folder_id:
        return []
    result = await session.execute(
        update(Message)
        .where(
            Message.id == any_(message_ids),  # type: ignore[arg-type]
            Message.folder_id == source_folder_id,
            Message.expunged_at.is_(None),
        )
        .values(folder_id=target_folder_id, imap_uid=None)
        .returning(Message.id)
    )
    return list(result.scalars().all())


async def expunge_bulk(
    session: AsyncSession,
    message_ids: list[uuid.UUID],
    *,
    expected_folder_id: uuid.UUID | None = None,
) -> int:
    """
    Permanently remove many messages at once -- see expunge() and
    set_flags_bulk() for the ANY-array batching.

    Args:
        session: Active AsyncSession (caller commits)
        message_ids: Messages to expunge
        expected_folder_id: Only messages still live in this folder -- see
            set_flags_bulk()

    Returns:
        The number of rows actually updated -- may be fewer than
        `len(message_ids)`
    """
    if not message_ids:
        return 0
    stmt = update(Message).where(Message.id == any_(message_ids))  # type: ignore[arg-type]
    if expected_folder_id is not None:
        stmt = stmt.where(Message.folder_id == expected_folder_id, Message.expunged_at.is_(None))
    result = await session.execute(stmt.values(expunged_at=text("now()")))
    return result.rowcount or 0  # type: ignore[attr-defined]


async def create_folder(
    session: AsyncSession,
    *,
    account_id: uuid.UUID,
    imap_name: str,
) -> uuid.UUID:
    """
    Insert a folder row -- enqueues an IMAP CREATE.

    IMAP has no parent-folder concept, so imap_name must already be the
    full separator-joined path; building it from a parent folder plus a
    separator read off an existing row of the account is the caller's job
    (see the contract's "Creating a folder" worked example).

    id carries no INSERT grant on folders, so this issues a Core INSERT
    naming only account_id/imap_name and reads the database-generated id
    back via RETURNING, rather than letting an ORM-constructed row send a
    client-side id the grant would reject.

    Available from PostIMAP service_version 1.3.0 onward -- gate the call
    site on postimap.contract.supports_folder_crud() first.

    Args:
        session: Active AsyncSession (caller commits)
        account_id: Account the folder belongs to
        imap_name: Full IMAP mailbox path, separator-joined

    Returns:
        The database-generated id of the new folder row
    """
    with sealing_for(account_id):
        result = await session.execute(
            insert(Folder).values(account_id=account_id, imap_name=imap_name).returning(Folder.id)
        )
    return cast(uuid.UUID, result.scalar_one())


async def delete_folder(session: AsyncSession, folder_id: uuid.UUID) -> None:
    """
    Delete a folder -- enqueues an IMAP DELETE.

    This destroys every message in the folder on the mail server,
    irreversibly; there is no undo. A delete the server refuses (deleting
    INBOX, for example) leaves the folder and its messages untouched and
    surfaces as a sync_error event rather than as a synchronous failure of
    this statement.

    Available from PostIMAP service_version 1.3.0 onward -- gate the call
    site on postimap.contract.supports_folder_crud() first.

    Args:
        session: Active AsyncSession (caller commits)
        folder_id: Folder to delete
    """
    await session.execute(
        update(Folder).where(Folder.id == folder_id).values(deleted_at=text("now()"))
    )


async def set_folder_idle(
    session: AsyncSession, folder_id: uuid.UUID, *, requested: bool
) -> None:
    """
    Ask PostIMAP to watch this folder for changes, or stop watching it.

    A watched folder holds its own IMAP connection open, so changes arrive
    in seconds instead of on the sync interval. PostIMAP answers on
    folders.idle_status rather than through this statement -- a server that
    does not support it, or a watch that exhausts its reconnection
    attempts, shows up there and in a notification, not as a failure here.

    Available from PostIMAP service_version 1.3.0 onward -- gate the call
    site on postimap.contract.supports_folder_crud() first.

    Args:
        session: Active AsyncSession (caller commits)
        folder_id: Folder to watch or stop watching
        requested: Whether the folder should be watched
    """
    await session.execute(
        update(Folder).where(Folder.id == folder_id).values(idle_requested=requested)
    )


async def acknowledge_notification(
    session: AsyncSession, account_id: uuid.UUID, notification_id: int,
) -> None:
    """
    Mark one sync_notifications row as seen.

    acknowledged_at is the only consumer-writable column on this table --
    everything else is PostIMAP's own account of an operation it gave up
    on. Available from PostIMAP service_version 1.3.0 onward -- gate the
    call site on postimap.contract.supports_sync_notifications() first.

    Args:
        session: Active AsyncSession (caller commits)
        account_id: The account the notification must belong to -- a row of
            any other account is left alone
        notification_id: The sync_notifications row to acknowledge
    """
    await session.execute(
        update(SyncNotification)
        .where(
            SyncNotification.id == notification_id, SyncNotification.account_id == account_id,
        )
        .values(acknowledged_at=text("now()"))
    )


async def acknowledge_all_notifications(session: AsyncSession, account_id: uuid.UUID) -> None:
    """
    Mark every unacknowledged notification for an account as seen.

    Args:
        session: Active AsyncSession (caller commits)
        account_id: Account whose notifications to acknowledge
    """
    await session.execute(
        update(SyncNotification)
        .where(
            SyncNotification.account_id == account_id,
            SyncNotification.acknowledged_at.is_(None),
        )
        .values(acknowledged_at=text("now()"))
    )


def draft_content(
    *, from_addr: str | None, to_addrs: list[str] | None, cc_addrs: list[str] | None,
    bcc_addrs: list[str] | None, subject: str | None, body_text: str | None,
    body_html: str | None, in_reply_to: str | None, references: list[str] | None,
) -> dict[str, Any]:
    """The value of a `draft` column (consumer contract, `outbox`)."""
    return {
        "from": from_addr,
        "to": to_addrs or [],
        "cc": cc_addrs or [],
        "bcc": bcc_addrs or [],
        "subject": subject,
        "body_text": body_text,
        "body_html": body_html,
        "in_reply_to": in_reply_to,
        "references": references or [],
    }


async def release_pending_send(session: AsyncSession, pending_send_id: uuid.UUID) -> None:
    """
    Turn a staged send into an outbox row under the same id, attachments
    included. Both tables seal the same content the same way, so this is a
    copy in the database, and nobody's keys are needed for it.

    A draft it would have replaced that is gone by now is not named: there is
    nothing left to replace, and that is no reason to keep the mail.

    Args:
        session: Active AsyncSession (caller commits, and holds the staged
            row's lock)
        pending_send_id: The staged send
    """
    replaced = (
        select(Message.id)
        .where(Message.id == PendingSend.replaces_message_id)
        .correlate(PendingSend)
        .scalar_subquery()
    )
    await session.execute(
        insert(Outbox).from_select(
            ["id", "account_id", "kind", "draft", "replaces_message_id"],
            select(
                PendingSend.id, PendingSend.account_id, literal("send"), PendingSend.draft,
                replaced,
            ).where(PendingSend.id == pending_send_id),
            include_defaults=False,
        )
    )
    await session.execute(
        insert(OutboxAttachment).from_select(
            ["id", "outbox_id", "meta", "data"],
            select(
                PendingSendAttachment.id, PendingSendAttachment.pending_send_id,
                PendingSendAttachment.meta, PendingSendAttachment.data,
            ).where(PendingSendAttachment.pending_send_id == pending_send_id),
            include_defaults=False,
        )
    )
    await session.execute(delete(PendingSend).where(PendingSend.id == pending_send_id))


async def insert_outbox(
    session: AsyncSession,
    *,
    account_id: uuid.UUID,
    kind: str,
    to_addrs: list[str] | None = None,
    cc_addrs: list[str] | None = None,
    bcc_addrs: list[str] | None = None,
    subject: str | None = None,
    body_text: str | None = None,
    body_html: str | None = None,
    from_addr: str | None = None,
    in_reply_to: str | None = None,
    references: list[str] | None = None,
    replaces_message_id: uuid.UUID | None = None,
    attachments: Sequence[
        tuple[str, str | None, bytes] | tuple[str, str | None, bytes, str | None]
    ]
    | None = None,
    id: uuid.UUID | None = None,
) -> Outbox:
    """
    Insert an outbox row -- a send (kind="send") or a draft (kind="draft").

    PostIMAP composes the MIME message once, sends it for kind="send", and
    appends a copy to the account's sent or drafts special-use folder. The
    appended copy flows back into messages through normal inbound sync,
    thread_id included -- in_reply_to/references is what makes it resolve
    onto the same thread as the message it replies to.

    Args:
        session: Active AsyncSession (caller commits)
        account_id: Account to send/draft from
        kind: "send" or "draft"
        to_addrs: Recipient addresses
        cc_addrs: CC addresses
        bcc_addrs: BCC addresses
        subject: Message subject
        body_text: Plain text body
        body_html: HTML body, optional
        from_addr: Sender address override; falls back to accounts.imap_user
        in_reply_to: The replied-to message's Message-ID header value
        references: Full References chain for threading
        replaces_message_id: The messages.id of the draft this row
            replaces. PostIMAP appends the replacement first and only then
            removes the named message, so editing a draft -- or sending
            one -- costs one insert instead of an expunge-then-insert with
            no ordering between them. Available from PostIMAP
            service_version 1.4.0 onward; gate the call site on
            postimap.contract.supports_draft_edit() first.
        attachments: (filename, content_type, data) tuples, inserted into
            outbox_attachments before the row is picked up. A fourth
            element, content_id, is optional -- set, it embeds the
            attachment inline for a matching cid:<content_id> reference in
            body_html instead of offering it as a download.
        id: Explicit primary key, optional. The column carries a Python-side
            default (uuid.uuid4), so leaving this unset behaves exactly as
            before; passed explicitly, it lets a caller that staged this
            send under its own id (see outbox/pending.py) hand the real
            outbox row the same identity, so it stays resolvable under the
            id it was accepted with all the way through delivery.

    Returns:
        The inserted Outbox row (flushed, not yet committed)
    """
    outbox = Outbox(
        id=id if id is not None else uuid.uuid4(),
        account_id=account_id,
        kind=kind,
        draft=draft_content(
            from_addr=from_addr, to_addrs=to_addrs, cc_addrs=cc_addrs, bcc_addrs=bcc_addrs,
            subject=subject, body_text=body_text, body_html=body_html,
            in_reply_to=in_reply_to, references=references,
        ),
        replaces_message_id=replaces_message_id,
    )
    with sealing_for(account_id):
        session.add(outbox)
        await session.flush()
        for attachment in attachments or []:
            filename, content_type, data, *rest = attachment
            session.add(
                OutboxAttachment(
                    outbox_id=outbox.id,
                    meta={
                        "filename": filename, "content_type": content_type,
                        "content_id": rest[0] if rest else None,
                    },
                    data=data,
                )
            )
        await session.flush()
        await session.refresh(outbox)
    return outbox


# --- DAV writes (calendars and contacts) --------------------------------
#
# Available from PostIMAP service_version 1.6.0 onward -- gate the call
# site on postimap.contract.supports_dav() first, the same discipline as
# folder CRUD and sync_notifications.


async def create_dav_account(
    session: AsyncSession,
    keys: NewAccount,
    *,
    owner: uuid.UUID,
    name: str,
    url: str,
    username: str,
    password: str,
    is_active: bool = True,
) -> DavAccount:
    """
    Insert a new dav_accounts row and its keys -- adding a CalDAV/CardDAV
    server. Runs inside `with keys.unsealed():`.

    PostIMAP detects the insert via postimap_events and starts discovery
    and backfill without a restart, the same as create_account().

    Args:
        session: Active AsyncSession (caller commits)
        keys: What `KeyService.new_account(..., dav=True)` made for it
        owner: Whose keys open it
        name: What the account is called
        url: The discovery URL, e.g. https://cloud.example.org/remote.php/dav/
        username: Login username
        password: Password (or app password)
        is_active: Whether PostIMAP should sync this account

    Returns:
        The inserted DavAccount row (flushed, not yet committed)
    """
    account = DavAccount(
        id=keys.account_id, key_holder_id=owner, name=name,
        connection={"url": url, "username": username, "password": password},
        is_active=is_active,
    )
    session.add(account)
    await session.flush()
    session.add_all(keys.rows)
    await session.flush()
    await session.refresh(account)
    return account


async def update_dav_account(
    session: AsyncSession,
    dav_account_id: uuid.UUID,
    **fields: Any,
) -> None:
    """
    Update a DAV account's name, password or is_active; what has the value
    asked for already is not written.

    Args:
        session: Active AsyncSession (caller commits)
        dav_account_id: DAV account to update
        **fields: Any of name, password, is_active
    """
    account = await session.get_one(DavAccount, dav_account_id, with_for_update=True)
    wanted = {k: v for k, v in fields.items() if k in ("name", "is_active")}
    if "password" in fields:
        wanted["connection"] = {**account.connection, "password": fields["password"]}
    with sealing_for(dav_account_id):
        for field, value in wanted.items():
            if getattr(account, field) != value:
                setattr(account, field, value)
        await session.flush()


async def delete_dav_account(session: AsyncSession, dav_account_id: uuid.UUID) -> None:
    """
    Permanently delete a DAV account and everything mirrored under it.

    Every dav_collections/dav_objects/dav_sync_queue row cascades via ON
    DELETE CASCADE -- there is nothing else to delete. Nothing on the
    server itself is touched; re-adding the account re-syncs it from
    scratch.

    Args:
        session: Active AsyncSession (caller commits)
        dav_account_id: DAV account to delete
    """
    await session.execute(delete(DavAccount).where(DavAccount.id == dav_account_id))


async def create_collection(
    session: AsyncSession,
    *,
    dav_account_id: uuid.UUID,
    kind: str,
    slug: str,
    display_name: str | None = None,
    color: str | None = None,
    description: str | None = None,
) -> DavCollection:
    """
    Insert a dav_collections row -- creating a calendar or address book.

    PostIMAP issues MKCALENDAR (or extended MKCOL for an address book) at
    <home>/<slug>/ and writes href back; a collection that already exists
    at that URL is adopted rather than failing, the same as folder create
    adopting an existing IMAP mailbox.

    Args:
        session: Active AsyncSession (caller commits)
        dav_account_id: The DAV account this collection belongs to
        kind: "calendar" or "addressbook"
        slug: The last path segment the collection gets on the server;
            set once, at creation
        display_name: The server's displayname property
        color: The server's calendar-color property (calendars only)
        description: The server's calendar-description/addressbook-description

    Returns:
        The inserted DavCollection row (flushed, not yet committed)
    """
    collection = DavCollection(
        account_id=dav_account_id, kind=kind, slug=slug,
        display_name=display_name, color=color, description=description,
    )
    with sealing_for(dav_account_id):
        session.add(collection)
        await session.flush()
        await session.refresh(collection)
    return collection


async def update_collection(
    session: AsyncSession,
    collection_id: uuid.UUID,
    **fields: Any,
) -> None:
    """
    Update a collection's own server properties.

    Args:
        session: Active AsyncSession (caller commits)
        collection_id: Collection to update
        **fields: Any of display_name, color, description, deleted_at
    """
    collection = await session.get(DavCollection, collection_id)
    if collection is None:
        return
    # The same text sealed again is other bytes, which PostIMAP would send to
    # the server as a change.
    for name, value in fields.items():
        if getattr(collection, name) != value:
            setattr(collection, name, value)
    with sealing_for(collection.account_id):
        await session.flush()


async def delete_collection(session: AsyncSession, collection_id: uuid.UUID) -> None:
    """
    Delete a calendar or address book -- destroys every object in it on
    the server, irreversibly. PostIMAP tombstones the mirrored rows in
    the same transaction that records the server's confirmation.

    Args:
        session: Active AsyncSession (caller commits)
        collection_id: Collection to delete
    """
    await session.execute(
        update(DavCollection).where(DavCollection.id == collection_id)
        .values(deleted_at=text("now()"))
    )


async def create_object(
    session: AsyncSession,
    *,
    dav_account_id: uuid.UUID,
    collection_id: uuid.UUID,
    data: str,
) -> DavObject:
    """
    Insert a dav_objects row -- a new event, task, journal entry or contact.

    kind is never named here: a BEFORE INSERT trigger derives it from the
    collection this row is inserted into, and the insert grant deliberately
    does not include it -- naming it explicitly would be one more place
    for it to disagree with the collection. href becomes <uid>.ics/.vcf
    from the parsed UID once the outbound processor's PUT lands; until
    then the parsed columns are NULL, same as a message row before its
    embedding is filled.

    Args:
        session: Active AsyncSession (caller commits)
        dav_account_id: The DAV account this object belongs to
        collection_id: The calendar or address book to create it in
        data: The whole iCalendar or vCard resource, verbatim

    Returns:
        The inserted DavObject row (flushed, not yet committed)
    """
    obj = DavObject(account_id=dav_account_id, collection_id=collection_id, data=data)
    with sealing_for(dav_account_id):
        session.add(obj)
        await session.flush()
        await session.refresh(obj)
    return obj


async def _settle_refusals(session: AsyncSession, object_id: uuid.UUID) -> None:
    """The person has acted on the entry again: what the server refused about
    it before is no longer news, and a new refusal gets a notice of its own."""
    await session.execute(
        update(DavNotification)
        .where(
            DavNotification.object_id == object_id, DavNotification.acknowledged_at.is_(None),
        )
        .values(acknowledged_at=text("now()"))
        .execution_options(synchronize_session=False)
    )


async def replace_object_data(session: AsyncSession, object_id: uuid.UUID, data: str) -> int:
    """
    Replace the whole body of an existing object -- an edit.

    Conditional on the etag the row holds, enforced server-side; a
    concurrent server-side change answers 412 and PostIMAP re-reads the
    server's copy over the row rather than accepting this write. The body the
    row holds already changes nothing, since PostIMAP compares the digest,
    unless the server refused it: then this is another try.

    Args:
        session: Active AsyncSession (caller commits)
        object_id: Object to edit
        data: The whole replacement iCalendar or vCard resource, verbatim

    Returns:
        The number of rows actually updated (0 or 1)
    """
    account_id = await session.scalar(
        select(DavObject.account_id).where(DavObject.id == object_id)
    )
    if account_id is None:
        return 0
    await _settle_refusals(session, object_id)
    with sealing_for(account_id):
        result = await session.execute(
            update(DavObject).where(DavObject.id == object_id)
            .values(data=data, data_digest=data)
        )
    return result.rowcount or 0  # type: ignore[attr-defined]


async def move_object(
    session: AsyncSession, object_id: uuid.UUID, target_collection_id: uuid.UUID,
) -> int:
    """
    Move an object to a different calendar or address book.

    One statement, the calendar counterpart of move_message(): a BEFORE
    UPDATE trigger nulls etag itself, so this never sets it explicitly --
    etag IS NULL is the pending-move signal once the row lands.

    Args:
        session: Active AsyncSession (caller commits)
        object_id: Object to move
        target_collection_id: Destination collection

    Returns:
        The number of rows actually updated (0 or 1)
    """
    await _settle_refusals(session, object_id)
    result = await session.execute(
        update(DavObject).where(DavObject.id == object_id)
        .values(collection_id=target_collection_id)
    )
    return result.rowcount or 0  # type: ignore[attr-defined]


async def delete_object(session: AsyncSession, object_id: uuid.UUID) -> int:
    """
    Delete an event, task, journal entry or contact. Soft delete; the row
    survives until retention removes it. Nextcloud moves the resource to
    its own trash bin rather than destroying it, and reports the href as
    gone all the same.

    Args:
        session: Active AsyncSession (caller commits)
        object_id: Object to delete

    Returns:
        The number of rows actually updated (0 or 1)
    """
    await _settle_refusals(session, object_id)
    result = await session.execute(
        update(DavObject).where(DavObject.id == object_id).values(deleted_at=text("now()"))
    )
    return result.rowcount or 0  # type: ignore[attr-defined]


async def acknowledge_dav_notification(session: AsyncSession, notification_id: int) -> None:
    """
    Mark one dav_notifications row as seen. acknowledged_at is the only
    consumer-writable column on this table.

    Args:
        session: Active AsyncSession (caller commits)
        notification_id: The dav_notifications row to acknowledge
    """
    await session.execute(
        update(DavNotification).where(DavNotification.id == notification_id)
        .values(acknowledged_at=text("now()"))
    )


async def acknowledge_all_dav_notifications(
    session: AsyncSession, dav_account_id: uuid.UUID,
) -> None:
    """
    Mark every unacknowledged dav_notifications row for a DAV account as seen.

    Args:
        session: Active AsyncSession (caller commits)
        dav_account_id: DAV account whose notifications to acknowledge
    """
    await session.execute(
        update(DavNotification).where(
            DavNotification.account_id == dav_account_id,
            DavNotification.acknowledged_at.is_(None),
        ).values(acknowledged_at=text("now()"))
    )


# --- Guarded writes, for the pipeline runner ---------------------------
#
# Every function below returns the rowcount its UPDATE actually touched
# rather than assuming the caller's intent landed. A message expunged or
# moved between a pipeline run reading the world and applying its effects
# makes the guard predicate fail closed: zero rows, and the caller records
# "not applied" instead of reporting an effect that silently did nothing --
# see rules/executor.py's move_to handler for the bug this exists to
# never reproduce.


async def move_message_guarded(
    session: AsyncSession,
    message_id: uuid.UUID,
    target_folder_id: uuid.UUID,
    *,
    expected_folder_id: uuid.UUID,
) -> int:
    """
    Move a message, only if it is still where the run last saw it.

    Args:
        session: Active AsyncSession (caller commits)
        message_id: Message to move
        target_folder_id: Destination folder
        expected_folder_id: The folder the run believes the message is
            currently in -- a mismatch means someone else moved it first

    Returns:
        1 if the move applied, 0 if the guard failed (message gone,
        expunged, or already moved elsewhere)
    """
    result = await session.execute(
        update(Message)
        .where(
            Message.id == message_id,
            Message.expunged_at.is_(None),
            Message.folder_id == expected_folder_id,
        )
        .values(folder_id=target_folder_id, imap_uid=None)
    )
    return result.rowcount or 0  # type: ignore[attr-defined]


async def set_flags_guarded(
    session: AsyncSession, message_id: uuid.UUID, *, expected_folder_id: uuid.UUID, **flags: bool,
) -> int:
    """
    Set flags, only if the message is still where the run last saw it.

    Args:
        session: Active AsyncSession (caller commits)
        message_id: Message to update
        expected_folder_id: The folder it was in
        **flags: Any of is_seen, is_flagged, is_answered, is_deleted

    Returns:
        1 if applied, 0 if the message is gone or was moved
    """
    if not flags:
        return 0
    result = await session.execute(
        update(Message)
        .where(
            Message.id == message_id, Message.folder_id == expected_folder_id,
            Message.expunged_at.is_(None),
        )
        .values(**flags)
    )
    return result.rowcount or 0  # type: ignore[attr-defined]


async def set_keywords_delta_guarded(
    session: AsyncSession, message_id: uuid.UUID, *, add: list[str], remove: list[str],
) -> int:
    """
    Add and/or remove keywords. The row is locked while the list is read,
    changed and written, so a keyword PostIMAP writes meanwhile is not lost,
    and a list that would stay the same is not written.

    Args:
        session: Active AsyncSession (caller commits)
        message_id: Message to update
        add: Keywords to add (deduplicated against the result)
        remove: Keywords to remove

    Returns:
        1 if the message now has the keywords asked for, 0 if it is gone
    """
    if not add and not remove:
        return 0
    row = (
        await session.execute(
            select(Message.account_id, Message.keywords)
            .where(Message.id == message_id, Message.expunged_at.is_(None))
            .with_for_update()
        )
    ).one_or_none()
    if row is None:
        return 0
    current = set(row.keywords or [])
    wanted = (current | set(add)) - set(remove)
    if wanted != current:
        with sealing_for(row.account_id):
            await session.execute(
                update(Message)
                .where(Message.id == message_id)
                .values(keywords=sorted(wanted) or None, keywords_hashes=sorted(wanted))
            )
    return 1


async def expunge_guarded(
    session: AsyncSession, message_id: uuid.UUID, *, expected_folder_id: uuid.UUID,
) -> int:
    """
    Expunge a message, only if it is still where the run last saw it.

    Args:
        session: Active AsyncSession (caller commits)
        message_id: Message to expunge
        expected_folder_id: The folder it was in

    Returns:
        1 if applied, 0 if it was already gone or was moved
    """
    result = await session.execute(
        update(Message)
        .where(
            Message.id == message_id, Message.folder_id == expected_folder_id,
            Message.expunged_at.is_(None),
        )
        .values(expunged_at=text("now()"))
    )
    return result.rowcount or 0  # type: ignore[attr-defined]


async def expunge_if_matches(
    session: AsyncSession,
    message_id: uuid.UUID,
    *,
    account_id: uuid.UUID,
    message_id_hash: bytes | None,
    raw_source_digest: bytes,
    size_bytes: int | None,
    received_at: datetime | None,
) -> int:
    """
    Expunge a message, but only the exact message a prior copy was
    verified against -- the glacier's (glacier/operations.py) most
    important guard.

    A glacier row's `origin_message_id` is a join hint, not a key: ids
    are never reused, but a UIDVALIDITY resync deletes and recreates a
    folder's rows, so between the copy-and-verify step and this one the
    id could in principle have drifted onto a different message under
    the same mirror row shape. Re-checking the account, the Message-ID
    header, the size, the date and the digest of the whole message, in
    the same statement as the expunge itself, makes it structurally
    impossible to destroy anything but the message that was actually
    copied and verified: a mismatch on any field touches zero rows
    rather than expunging the wrong message.

    The header is compared by its blind index, which the copy took over
    from the live row. It, the size and the date use IS NOT DISTINCT FROM:
    each can legitimately be NULL and must still compare equal to another
    NULL rather than fail to match a message against itself.

    Args:
        session: Active AsyncSession (caller commits)
        message_id: The live messages.id believed to be the source of a
            verified glacier copy
        account_id: The account the copy was made under
        message_id_hash: The Message-ID's blind index recorded at copy time
        raw_source_digest: The digest the copy was opened and checked against
        size_bytes: The size recorded at copy time
        received_at: The received_at recorded at copy time

    Returns:
        1 if the exact matching message was expunged, 0 if nothing
        matched (the message is gone, already expunged, or no longer the
        message that was copied)
    """
    result = await session.execute(
        update(Message)
        .where(
            Message.id == message_id,
            Message.account_id == account_id,
            Message.expunged_at.is_(None),
            type_coerce(Message.message_id_hash, LargeBinary).is_not_distinct_from(
                message_id_hash,
            ),
            type_coerce(Message.raw_source_digest, LargeBinary) == raw_source_digest,
            Message.size_bytes.is_not_distinct_from(size_bytes),
            Message.received_at.is_not_distinct_from(received_at),
        )
        .values(expunged_at=text("now()"))
    )
    return result.rowcount or 0  # type: ignore[attr-defined]


async def insert_outbox_append(
    session: AsyncSession,
    *,
    account_id: uuid.UUID,
    raw_source: ScalarSelect[Any],
    target_folder_id: uuid.UUID,
    flags: list[str],
    internal_date: datetime,
) -> uuid.UUID:
    """
    Insert an outbox row that appends exact bytes to a chosen folder --
    the glacier's restore mechanism (glacier/restore.py), and the only
    outbox kind that does not compose a message or send anything.

    Unlike kind="send"/"draft", PostIMAP does not recompose these bytes
    from structured fields: `raw_source` is appended verbatim, so the
    restored message's Message-ID, DKIM signature, every received
    header and the exact original MIME survive unchanged.
    `target_folder_id` picks the destination directly rather than by
    special-use, since a restore targets whichever folder the message
    came from (or was rerouted to), not the account's Sent or Drafts.

    Args:
        session: Active AsyncSession (caller commits)
        account_id: Account to append into
        raw_source: Where the exact RFC822 bytes to APPEND are stored: they
            are sealed in the outbox as they are there, so they are copied in
            the database
        target_folder_id: Destination folder
        flags: IMAP flags and keywords to set on the appended message
        internal_date: The APPEND date-time argument

    Returns:
        The inserted Outbox row (flushed, not yet committed)
    """
    outbox_id = uuid.uuid4()
    with sealing_for(account_id):
        await session.execute(
            insert(Outbox).values(
                id=outbox_id, account_id=account_id, kind="append",
                raw_source=type_coerce(raw_source, Outbox.raw_source.type),
                target_folder_id=target_folder_id, draft={"flags": flags},
                internal_date=internal_date,
            )
        )
    return outbox_id

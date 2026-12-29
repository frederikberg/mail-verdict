"""
MCP server tools for MailVerdict.

Reads from Postgres, writes through postimap/actions.py -- never touches
IMAP/SMTP directly. Mail tools: search_mail, list_mails, get_mail,
get_thread, list_folders, list_accounts, move_mail, mark_mail, tag_mail,
get_verdict, submit_spam_feedback, send_mail, draft_mail, reply_mail,
get_stats, semantic_search_mail, get_semantic_status, list_orders, get_order.
Calendar and contact tools:
list_calendars, list_events, get_event, create_event, update_event,
delete_event, respond_to_event, list_addressbooks, list_contacts,
search_contacts, get_contact, create_contact, update_contact,
delete_contact.

The calendar and contact tools wrap the same api/calendar_events.py,
api/calendars.py and api/contacts.py functions the REST endpoints call --
never a second copy of that logic. Each is called directly as a plain
async function (the @router decorator does not wrap it), with its
HTTPException translated into the {"error": ...} shape these tools use
instead of raising.

Every tool acts for the caller its request carries (current_scope()): it
reads and writes only that user's accounts, and a tool naming an account or
message of anyone else's answers with an error and nothing of theirs.
"""

from __future__ import annotations

import base64
import binascii
import functools
import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime as _datetime
from datetime import timezone as _timezone
from typing import Any, Literal, TypeVar, cast

from fastapi import HTTPException
from fastmcp import FastMCP
from sqlalchemy import select, text

from mail_verdict.api.access import ensure_message_access
from mail_verdict.api.calendar_events import (
    create_event as _create_calendar_event,
)
from mail_verdict.api.calendar_events import (
    delete_event as _delete_calendar_event,
)
from mail_verdict.api.calendar_events import (
    get_event as _get_calendar_event,
)
from mail_verdict.api.calendar_events import (
    list_events as _list_calendar_events,
)
from mail_verdict.api.calendar_events import (
    respond_to_event as _respond_to_calendar_event,
)
from mail_verdict.api.calendar_events import (
    search_events as _search_calendar_events,
)
from mail_verdict.api.calendar_events import (
    update_event as _update_calendar_event,
)
from mail_verdict.api.calendars import (
    list_addressbooks as _list_addressbooks,
)
from mail_verdict.api.calendars import (
    list_calendars as _list_calendars,
)
from mail_verdict.api.contacts import (
    create_contact as _create_contact,
)
from mail_verdict.api.contacts import (
    delete_contact as _delete_contact,
)
from mail_verdict.api.contacts import (
    get_contact as _get_contact,
)
from mail_verdict.api.contacts import (
    list_contacts as _list_contacts,
)
from mail_verdict.api.contacts import (
    search_contacts as _search_contacts,
)
from mail_verdict.api.contacts import (
    update_contact as _update_contact,
)
from mail_verdict.api.deps import current_scope
from mail_verdict.api.identities import resolve_send_from_addr
from mail_verdict.api.locked import LockedMiddleware
from mail_verdict.api.mails import _announce_glacier_change
from mail_verdict.api.mails import get_message_quote as _get_message_quote
from mail_verdict.api.mails import list_message_page as _list_message_page
from mail_verdict.api.mcp_reply import (
    ForwardDraft,
    ReplyDraft,
    authored_body_html,
    build_quote_wrapper_html,
    derive_forward,
    derive_reply,
    match_identity,
    merge_addresses,
)
from mail_verdict.api.orders import get_order as _get_order
from mail_verdict.api.orders import list_orders as _list_orders
from mail_verdict.api.outbox import replay_submission, require_recipients
from mail_verdict.api.schemas import (
    ContactAddressIO,
    ContactCreateRequest,
    ContactEmailIO,
    ContactPhoneIO,
    ContactUpdateRequest,
    EventAttendeeIn,
    EventCreateRequest,
    EventDeleteRequest,
    EventReminder,
    EventUpdateRequest,
    OutboxResponse,
    RespondRequest,
)
from mail_verdict.auth.mcp_gate import ScopedKeyMiddleware
from mail_verdict.auth.scope import ScopeDenied
from mail_verdict.config import get_config
from mail_verdict.core.image_sanitizer import restore_remote_images
from mail_verdict.core.outbound_sanitizer import sanitize_outbound_html
from mail_verdict.database.connection import get_db_connection
from mail_verdict.database.models import (
    Account,
    AccountPrefs,
    Folder,
    GlacierMessage,
    Identity,
    Message,
    TagSource,
)
from mail_verdict.database.projection import MessageDisplay
from mail_verdict.database.repository import (
    FolderRepository,
    MessageRepository,
    TagRepository,
    VerdictRepository,
)
from mail_verdict.glacier.operations import glacier_message_now
from mail_verdict.glacier.restore import start_restore
from mail_verdict.glacier.rows import resolve_glacier_id
from mail_verdict.outbox.submissions import record_submission
from mail_verdict.postimap.actions import insert_outbox, move_message, set_flags
from mail_verdict.processes.search import SearchUnavailable
from mail_verdict.search.client import MailFilter
from mail_verdict.search.mail import search_mail as _search_mail

mcp = FastMCP(
    name="mail-verdict",
    instructions=(
        "AI-powered email management. Search, read, move, tag and send mail across "
        "one or more IMAP accounts; inspect and correct spam verdicts."
    ),
)
# A scoped access key sees and calls only the tools its grant holds.
mcp.add_middleware(ScopedKeyMiddleware(mcp))
mcp.add_middleware(LockedMiddleware(mcp))


def _parse_instant(value: str | None) -> _datetime | None:
    """An ISO 8601 time from a tool argument; without an offset it is UTC."""
    if not value:
        return None
    parsed = _datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=_timezone.utc)


def _message_summary(
    msg: Message | GlacierMessage | MessageDisplay, *, is_glacier: bool = False,
) -> dict[str, Any]:
    """Convert a Message (or a visible GlacierMessage -- same field names,
    see that model's own docstring) to a summary dict for MCP responses.

    `is_glacier` must be given explicitly by the caller whenever `msg`
    could have come from a union spanning both tables -- imap_uid alone
    cannot tell a glacier row (always NULL) from a live one with a move
    pending (also NULL); a result says which it is itself."""
    return {
        "id": str(msg.id),
        "account_id": str(msg.account_id),
        "folder_id": str(msg.folder_id),
        "thread_id": str(msg.thread_id),
        "subject": msg.subject,
        "from_addr": msg.from_addr,
        "received_at": msg.received_at.isoformat() if msg.received_at else None,
        "is_seen": msg.is_seen,
        "is_flagged": msg.is_flagged,
        "is_truncated": msg.is_truncated,
        "pending_sync": False if is_glacier else msg.imap_uid is None,
        "is_glacier": is_glacier,
    }


_Tool = TypeVar("_Tool", bound=Callable[..., Awaitable[Any]])


def _refuses_foreign(
    shape: Literal["error", "success", "list"] = "error",
) -> Callable[[_Tool], _Tool]:
    """Answer a call naming an account or message of someone else's with the
    tool's own error shape -- {"error": ...}, {"success": False, "error":
    ...}, or a one-element list of the first -- instead of raising."""

    def decorate(tool: _Tool) -> _Tool:
        @functools.wraps(tool)
        async def refusing(*args: Any, **kwargs: Any) -> Any:
            try:
                return await tool(*args, **kwargs)
            except ScopeDenied as exc:
                error: dict[str, Any] = {"error": exc.detail}
                if shape == "success":
                    return {"success": False, **error}
                return [error] if shape == "list" else error

        return cast(_Tool, refusing)

    return decorate


def _endpoint_error(exc: HTTPException | ValueError) -> dict[str, Any]:
    """An api/ router's HTTPException, or a bad uuid.UUID(...)
    (ValueError), in the {"error": ...} shape these tools return instead
    of letting it surface as a raised exception."""
    return {"error": str(exc.detail) if isinstance(exc, HTTPException) else str(exc)}


@mcp.tool(
    name="search_mail",
    annotations={
        "title": "Search Mail",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def search_mail(
    query: str,
    account_id: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """
    Search emails by their words (subject, sender, recipients, body). Every
    word has to be there, as a word, the beginning of one or, from four
    letters on, a part of one; "a phrase", -without and OR work. When nothing
    matches, words of subject and sender that are spelled almost the same are
    tried.

    Args:
        query: Search query text
        account_id: Optional account UUID to scope the search to one account
        limit: Max results, 1-100 (default 20)

    Returns:
        results: message summaries with id, account_id, subject, from_addr,
        received_at, is_seen, is_flagged and a snippet; matches in the subject
        first, then in the sender, then elsewhere, each newest first.
        catching_up: true while the search index is still being filled, as
        after an outage -- then mail can be missing from the results, so do
        not conclude that something does not exist
    """
    scope = await current_scope()
    try:
        page = await _search_mail(
            get_db_connection(), scope, query,
            MailFilter(uuid.UUID(account_id) if account_id else None), terms=True,
            limit=min(max(limit, 1), 100),
        )
    except SearchUnavailable:
        return {"error": "search_unavailable"}
    return {
        "results": [
            {
                **_message_summary(hit.message, is_glacier=hit.message.is_glacier),
                "snippet": hit.snippet,
            }
            for hit in page.hits
        ],
        "catching_up": page.catching_up,
    }


@mcp.tool(
    name="list_mails",
    annotations={
        "title": "List Mails",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
@_refuses_foreign("list")
async def list_mails(
    account_id: str,
    folder_id: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """
    List recent emails in an account, newest first.

    Args:
        account_id: Account UUID to list mail from
        folder_id: Optional folder UUID to scope to one folder
        limit: Max results, 1-100 (default 20)

    Returns:
        List of message summaries, newest received_at first
    """
    account_uuid = uuid.UUID(account_id)
    (await current_scope()).require_account(account_uuid)
    db = get_db_connection()
    async with db.session() as session:
        page = await _list_message_page(
            session, account_id=account_uuid,
            folder_id=uuid.UUID(folder_id) if folder_id else None,
            folder_scope=None, threaded=False, is_seen=None, since=None,
            before=None, after=None, around=None, limit=min(limit, 100),
        )
    return [
        {
            "id": str(m.id), "account_id": str(m.account_id), "folder_id": str(m.folder_id),
            "thread_id": str(m.thread_id), "subject": m.subject, "from_addr": m.from_addr,
            "received_at": m.received_at.isoformat() if m.received_at else None,
            "is_seen": m.is_seen, "is_flagged": m.is_flagged, "is_truncated": m.is_truncated,
            "pending_sync": m.pending_sync, "is_glacier": m.is_glacier,
        }
        for m in page.messages
    ]


@mcp.tool(
    name="get_mail",
    annotations={
        "title": "Get Mail",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
@_refuses_foreign()
async def get_mail(mail_id: str) -> dict[str, Any]:
    """
    Get full email details by ID: subject, sender, recipients, body, flags,
    attachments.

    Args:
        mail_id: Message UUID

    Returns:
        Full message content, or {"error": "Message not found"}
    """
    from mail_verdict.database.repository import list_attachments_for_mails

    db = get_db_connection()
    mail_uuid = uuid.UUID(mail_id)
    scope = await current_scope()
    is_glacier = False
    async with db.session() as session:
        if await ensure_message_access(session, scope, mail_uuid) is None:
            return {"error": "Message not found"}
        result = await session.execute(
            select(Message).where(Message.id == mail_uuid, Message.expunged_at.is_(None))
        )
        msg: Message | GlacierMessage | None = result.scalar_one_or_none()
        if msg is None:
            # mail_id may be a glacier row's own id, or the *original*
            # live id a message held before it was glaciered -- either
            # way this resolves to the glacier row, whose own id is what
            # mail_tags/verdicts/attachments are repointed to at glacier
            # time (design section 2.5).
            glacier_id = await resolve_glacier_id(session, mail_uuid)
            if glacier_id is not None:
                glacier_result = await session.execute(
                    select(GlacierMessage).where(GlacierMessage.id == glacier_id)
                )
                msg = glacier_result.scalar_one_or_none()
            is_glacier = msg is not None
        if msg is None:
            # Not glaciered -- an ordinary expunge (moved by another mail
            # client). Nothing repoints tags/attachments for that case,
            # so the expunged row's own id still keys them correctly.
            stale_result = await session.execute(
                select(Message).where(Message.id == mail_uuid)
            )
            msg = stale_result.scalar_one_or_none()
        if msg is None:
            return {"error": "Message not found"}

        attachments = (await list_attachments_for_mails(session, [msg.id]))[msg.id]

    return {
        **_message_summary(msg, is_glacier=is_glacier),
        "message_id": msg.message_id,
        "to_addrs": msg.to_addrs,
        "cc_addrs": msg.cc_addrs,
        "body_text": msg.body_text,
        "is_answered": msg.is_answered,
        "is_draft": msg.is_draft,
        "keywords": msg.keywords or [],
        "attachments": [
            {
                "id": str(a.id), "filename": a.filename,
                "content_type": a.content_type, "size_bytes": a.size_bytes,
            }
            for a in attachments
        ],
    }


@mcp.tool(
    name="get_thread",
    annotations={
        "title": "Get Mail Thread",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
@_refuses_foreign("list")
async def get_thread(mail_id: str) -> list[dict[str, Any]]:
    """
    Get every message in this message's conversation, across folders, ascending.

    Args:
        mail_id: Any message UUID belonging to the thread

    Returns:
        List of message summaries ordered oldest to newest, or a single
        {"error": ...} dict if the message does not exist
    """
    db = get_db_connection()
    mail_uuid = uuid.UUID(mail_id)
    scope = await current_scope()
    async with db.session() as session:
        anchor = (
            await session.execute(
                select(Message.thread_id, Message.account_id).where(Message.id == mail_uuid)
            )
        ).one_or_none()
        if anchor is None:
            anchor = (
                await session.execute(
                    select(GlacierMessage.thread_id, GlacierMessage.account_id).where(
                        GlacierMessage.id == mail_uuid, GlacierMessage.visible_at.is_not(None),
                    )
                )
            ).one_or_none()
        if anchor is None:
            return [{"error": "Message not found"}]
        thread_id, account_id = anchor
        scope.require_account(account_id)

        # A conversation is never entirely one table once any of its
        # messages has been glaciered -- see api/mails.py's get_thread
        # for the full reasoning (its thread_id is unchanged by
        # glaciering, design section 3.9).
        live_result = await session.execute(
            select(Message)
            .where(
                Message.thread_id == thread_id, Message.account_id == account_id,
                Message.expunged_at.is_(None),
            )
        )
        live_messages: list[Message | GlacierMessage] = list(live_result.scalars().all())
        glacier_result = await session.execute(
            select(GlacierMessage).where(
                GlacierMessage.thread_id == thread_id, GlacierMessage.account_id == account_id,
                GlacierMessage.visible_at.is_not(None),
            )
        )
        glacier_messages = list(glacier_result.scalars().all())
        glacier_ids = {m.id for m in glacier_messages}

        _min_dt = _datetime.min.replace(tzinfo=_timezone.utc)
        messages = sorted(
            [*live_messages, *glacier_messages], key=lambda m: m.received_at or _min_dt,
        )

    return [_message_summary(m, is_glacier=m.id in glacier_ids) for m in messages]


@mcp.tool(
    name="list_folders",
    annotations={
        "title": "List Folders",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
@_refuses_foreign("list")
async def list_folders(account_id: str) -> list[dict[str, Any]]:
    """
    List all folders for an account.

    Args:
        account_id: Account UUID

    Returns:
        List of folders with id, imap_name, special_use, last_synced_at
    """
    account_uuid = uuid.UUID(account_id)
    (await current_scope()).require_account(account_uuid)
    db = get_db_connection()
    folder_repo = FolderRepository(db)
    folders = await folder_repo.get_by_account(account_uuid)
    result = [
        {
            "id": str(f.id),
            "imap_name": f.imap_name,
            "display_name": f.display_name,
            "special_use": f.special_use,
            "last_synced_at": f.last_synced_at.isoformat() if f.last_synced_at else None,
        }
        for f in folders
    ]
    async with db.session() as session:
        prefs = (
            await session.execute(
                select(AccountPrefs).where(AccountPrefs.account_id == account_uuid)
            )
        ).scalar_one_or_none()
    if prefs is not None and prefs.glacier_enabled and prefs.glacier_folder_id is not None:
        result.append(
            {
                "id": str(prefs.glacier_folder_id), "imap_name": "Glacier",
                "display_name": None, "special_use": None, "last_synced_at": None,
            }
        )
    return result


@mcp.tool(
    name="list_accounts",
    annotations={
        "title": "List Accounts",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def list_accounts() -> list[dict[str, Any]]:
    """
    List the caller's own mail accounts.

    Returns:
        List of accounts with id, name, host, active status, sync state
    """
    scope = await current_scope()
    db = get_db_connection()
    async with db.session() as session:
        result = await session.execute(
            select(Account).where(scope.account_filter(Account.id))
        )
        accounts = sorted(result.scalars(), key=lambda a: a.name)

    return [
        {
            "id": str(a.id),
            "name": a.name,
            "imap_host": a.imap_host,
            "is_active": a.is_active,
            "state": a.state,
        }
        for a in accounts
    ]


@mcp.tool(
    name="move_mail",
    annotations={
        "title": "Move Mail",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
@_refuses_foreign("success")
async def move_mail(mail_id: str, target_folder: str) -> dict[str, Any]:
    """
    Move a message to a different folder by that folder's IMAP name.

    PostIMAP's own trigger propagates the move to IMAP asynchronously.
    "Glacier" moves the message into the account's glacier instead --
    off the mail server for good -- if that account has one enabled;
    moving a message already in the glacier to any other name restores
    it.

    Args:
        mail_id: Message UUID to move
        target_folder: Target folder's IMAP name (see list_folders), or
            "Glacier"

    Returns:
        {"success": bool, "message"/"error": str}
    """
    db = get_db_connection()
    scope = await current_scope()
    async with db.session() as session:
        await ensure_message_access(session, scope, uuid.UUID(mail_id))
        msg_result = await session.execute(
            select(Message.id, Message.account_id).where(Message.id == uuid.UUID(mail_id))
        )
        msg = msg_result.one_or_none()
        if msg is None:
            glacier_row = (
                await session.execute(
                    select(GlacierMessage.account_id).where(
                        GlacierMessage.id == uuid.UUID(mail_id),
                        GlacierMessage.visible_at.is_not(None),
                    )
                )
            ).scalar_one_or_none()
            if glacier_row is None:
                return {"success": False, "error": "Message not found"}
            folder = (
                await session.execute(
                    select(Folder).where(
                        Folder.account_id == glacier_row, Folder.imap_name == target_folder,
                    )
                )
            ).scalar_one_or_none()
            if folder is None:
                return {"success": False, "error": f"Folder not found: {target_folder}"}
            restore_outcome = await start_restore(db, uuid.UUID(mail_id), folder.id)
            return {
                "success": restore_outcome.ok,
                "message": restore_outcome.reason or f"Restoring to {target_folder}",
            }

        if target_folder == "Glacier":
            prefs = (
                await session.execute(
                    select(AccountPrefs).where(AccountPrefs.account_id == msg.account_id)
                )
            ).scalar_one_or_none()
            if prefs is None or not prefs.glacier_enabled:
                return {"success": False, "error": "This account has no glacier enabled"}
            outcome = await glacier_message_now(db, msg.id)
            return {"success": outcome.ok, "message": outcome.reason or "Moved to Glacier"}

        folder_result = await session.execute(
            select(Folder).where(
                Folder.account_id == msg.account_id, Folder.imap_name == target_folder,
            )
        )
        folder = folder_result.scalar_one_or_none()
        if folder is None:
            return {"success": False, "error": f"Folder not found: {target_folder}"}

        await move_message(session, msg.id, folder.id)

    return {"success": True, "message": f"Moved to {target_folder}"}


@mcp.tool(
    name="mark_mail",
    annotations={
        "title": "Mark Mail",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
@_refuses_foreign("success")
async def mark_mail(
    mail_id: str,
    is_seen: bool | None = None,
    is_flagged: bool | None = None,
) -> dict[str, Any]:
    """
    Set read/unread and/or flagged/unflagged state on a message.

    Args:
        mail_id: Message UUID
        is_seen: Set read (true) or unread (false); omit to leave unchanged
        is_flagged: Set flagged (true) or unflagged (false); omit to leave unchanged

    Returns:
        {"success": bool, "error": str} on failure
    """
    flags: dict[str, bool] = {}
    if is_seen is not None:
        flags["is_seen"] = is_seen
    if is_flagged is not None:
        flags["is_flagged"] = is_flagged
    if not flags:
        return {"success": False, "error": "Provide at least one of is_seen, is_flagged"}

    db = get_db_connection()
    mail_uuid = uuid.UUID(mail_id)
    scope = await current_scope()
    async with db.session() as session:
        live_account_id = await session.scalar(
            select(Message.account_id).where(Message.id == mail_uuid)
        )
        if live_account_id is not None:
            scope.require_account(live_account_id)
            await set_flags(session, mail_uuid, **flags)
            return {"success": True}

        # A glaciered message has no PostIMAP-managed row to write flags
        # onto -- MailVerdict owns these columns directly on the glacier
        # row instead (design section 6), the same as the web API's
        # mark_read/flag actions on one.
        glacier_row = (
            await session.execute(
                select(GlacierMessage.account_id, GlacierMessage.folder_id).where(
                    GlacierMessage.id == mail_uuid, GlacierMessage.visible_at.is_not(None),
                )
            )
        ).one_or_none()
        if glacier_row is None:
            return {"success": False, "error": "Message not found"}
        scope.require_account(glacier_row.account_id)

        set_clause = ", ".join(f"{column} = :{column}" for column in flags)
        await session.execute(
            text(f"UPDATE glacier_messages SET {set_clause} WHERE id = :id"),  # noqa: S608
            {**flags, "id": mail_uuid},
        )
    await _announce_glacier_change(glacier_row.account_id, mail_uuid, glacier_row.folder_id)

    return {"success": True}


@mcp.tool(
    name="tag_mail",
    annotations={
        "title": "Tag Mail",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
@_refuses_foreign("success")
async def tag_mail(mail_id: str, tag_name: str, source: str = "user") -> dict[str, Any]:
    """
    Add a tag to a message.

    Args:
        mail_id: Message UUID
        tag_name: Tag string to add
        source: Tag source: user, rule, enrichment, spam, or imap (default user)

    Returns:
        {"success": bool, "tag_name": str, "source": str}
    """
    db = get_db_connection()
    async with db.session() as session:
        if await ensure_message_access(session, await current_scope(), uuid.UUID(mail_id)) is None:
            return {"success": False, "error": "Message not found"}
    tag_repo = TagRepository(db)

    source_map = {
        "user": TagSource.USER,
        "rule": TagSource.RULE,
        "enrichment": TagSource.ENRICHMENT,
        "spam": TagSource.SPAM,
        "imap": TagSource.IMAP,
    }
    tag_source = source_map.get(source, TagSource.USER)

    tag = await tag_repo.add_tag(uuid.UUID(mail_id), tag_name, tag_source)
    return {"success": True, "tag_name": tag.tag_name, "source": tag.source.value}


@mcp.tool(
    name="get_verdict",
    annotations={
        "title": "Get Spam Verdict",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
@_refuses_foreign()
async def get_verdict(mail_id: str) -> dict[str, Any] | None:
    """
    Get the latest spam verdict for a message.

    Args:
        mail_id: Message UUID

    Returns:
        Verdict details (is_spam, model_used, reasoning, source, created_at)
        or None if no verdict has been issued
    """
    db = get_db_connection()
    async with db.session() as session:
        await ensure_message_access(session, await current_scope(), uuid.UUID(mail_id))
    verdict_repo = VerdictRepository(db)
    verdict = await verdict_repo.get_latest_for_mail(uuid.UUID(mail_id))
    if verdict is None:
        return None

    return {
        "id": str(verdict.id),
        "message_id": str(verdict.mail_id),
        "is_spam": verdict.is_spam,
        "model_used": verdict.model_used,
        "reasoning": verdict.reasoning,
        "source": verdict.source.value,
        "created_at": verdict.created_at.isoformat(),
    }


@mcp.tool(
    name="submit_spam_feedback",
    annotations={
        "title": "Submit Spam Feedback",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
@_refuses_foreign("success")
async def submit_spam_feedback(mail_id: str, account_id: str, is_spam: bool) -> dict[str, Any]:
    """
    Record a ruling on a message's spam classification, and move it to
    match -- see SpamFeedbackHandler.apply_human_ruling for exactly what
    moves and when. One call does both; nothing else needs to be paired
    with it.

    Args:
        mail_id: Message UUID
        account_id: Account UUID the message belongs to
        is_spam: The ruling

    Returns:
        {"success": bool, "message": str}
    """
    from mail_verdict.spam.feedback import FolderResolutionError
    from mail_verdict.spam.processor import get_spam_processor

    account_uuid = uuid.UUID(account_id)
    (await current_scope()).require_account(account_uuid)
    if await MessageRepository(get_db_connection()).get_by_id(
        account_uuid, uuid.UUID(mail_id),
    ) is None:
        return {"success": False, "error": "Message not found"}

    processor = get_spam_processor()
    if processor is None:
        return {"success": False, "error": "Spam feedback handler not available"}

    try:
        outcome = await processor.feedback.apply_human_ruling(
            uuid.UUID(mail_id), account_uuid, is_spam=is_spam,
        )
    except FolderResolutionError as exc:
        return {"success": False, "error": f"No {exc.role} folder found for this account"}
    if not outcome.recorded:
        return {"success": False, "message": "Feedback processing failed"}
    if not outcome.applied:
        return {
            "success": True,
            "message": "Feedback recorded; the message is not in Junk, so nothing moved",
        }
    return {"success": True, "message": "Feedback recorded"}


async def _create_outbox_row(
    *,
    account_id: str,
    kind: str,
    to: list[str],
    subject: str,
    body_text: str,
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    body_html: str | None = None,
    in_reply_to: str | None = None,
    references: list[str] | None = None,
    identity_id: str | None = None,
    attachments: Sequence[tuple[str, str | None, bytes]] | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Shared insert path for send_mail, draft_mail and reply_mail. A key
    already used answers with the row it created -- the same record POST
    /outbox keeps, so a key means the same thing on both surfaces.
    Keyword-only throughout: a positional call silently reassigns every
    argument after wherever a new parameter lands, and every caller here
    is already internal to this module, so there is no positional caller
    to preserve.

    require_recipients, replay_submission and resolve_send_from_addr are
    REST endpoint helpers that raise HTTPException -- a missing
    recipient on a send, a key reused for a different kind, a bad or
    foreign identity_id -- and a malformed id string raises ValueError.
    Both are caught here rather than left to surface as a raised
    exception, so every caller of this function gets the same
    {"success": False, "error": ...} shape on any of them."""
    try:
        if kind == "send":
            require_recipients(to, cc, bcc)
        db = get_db_connection()
        account_uuid = uuid.UUID(account_id)
        scope = await current_scope()
        scope.require_account(account_uuid)
        key = uuid.UUID(idempotency_key) if idempotency_key else None
        # Only a keyed send is stored per user, so only it needs to know who.
        user_id = scope.require_user() if key is not None else None
        async with db.session() as session:
            if key is not None and user_id is not None:
                repeat = await replay_submission(session, user_id, key, kind)
                if repeat is not None:
                    status = repeat.status if isinstance(repeat, OutboxResponse) else "pending"
                    return {"success": True, "outbox_id": str(repeat.id), "status": status}
            from_addr = await resolve_send_from_addr(
                session, account_uuid, uuid.UUID(identity_id) if identity_id else None,
            )
            outbox = await insert_outbox(
                session,
                account_id=account_uuid,
                kind=kind,
                from_addr=from_addr,
                to_addrs=to,
                cc_addrs=cc,
                bcc_addrs=bcc,
                subject=subject,
                body_text=body_text,
                body_html=body_html,
                in_reply_to=in_reply_to,
                references=references,
                attachments=attachments,
            )
            if key is not None and user_id is not None:
                await record_submission(session, user_id, key, kind, outbox.id)
            return {"success": True, "outbox_id": str(outbox.id), "status": outbox.status}
    except (HTTPException, ValueError) as exc:
        return {"success": False, **_endpoint_error(exc)}


@mcp.tool(
    name="send_mail",
    annotations={
        "title": "Send Mail",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": True,
    },
)
async def send_mail(
    account_id: str,
    to: list[str],
    subject: str,
    body_text: str,
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    in_reply_to: str | None = None,
    references: list[str] | None = None,
    identity_id: str | None = None,
    attachments: list[dict[str, Any]] | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """
    Send an email through the given account's SMTP settings.

    Inserts an outbox row; PostIMAP composes and sends it, then appends a
    copy to Sent. This is irreversible once accepted by the SMTP server.

    It also goes at once. The undo window the REST POST /outbox offers a
    person is not applied here and cannot be cancelled from here -- there
    is nobody watching a grace period on an agent's behalf.

    Pass an idempotency_key whenever a call might be retried: a call that
    timed out may still have sent, and the same key again returns the row
    the first call created instead of sending a second time.

    Args:
        account_id: Account UUID to send from (must have smtp_host/smtp_port set)
        to: Recipient email addresses
        subject: Message subject
        body_text: Plain text body
        cc: CC addresses, optional
        bcc: BCC addresses, optional
        in_reply_to: Message-ID header of the message being replied to, with
            angle brackets, for threading (optional)
        references: Full References chain for threading (optional)
        identity_id: Identity UUID to send as, optional -- falls back to the
            account's default identity, or its imap_user if it has none.
            Identities are managed via the REST API's /identities endpoints,
            not exposed as an MCP tool
        attachments: [{"filename": str, "content_type": str | None,
            "data_base64": str}, ...], optional -- the MCP server is
            reached over HTTP with no access to the caller's filesystem,
            so content travels as base64 rather than a path
        idempotency_key: A UUID generated once per message, optional --
            repeating it returns the first call's row rather than sending
            again

    Returns:
        {"success": bool, "outbox_id": str, "status": str} -- status starts
        "pending"; poll get_stats or list_mails, or watch outbox.updated SSE,
        to see it transition to sent/failed/dead. {"success": False,
        "error": str} on a bad attachment, a bad identity_id, or a send
        with no recipient at all.
    """
    decoded_attachments = _decode_attachments(attachments)
    if isinstance(decoded_attachments, dict):
        return {"success": False, **decoded_attachments}
    limit_error = _check_attachment_limits(decoded_attachments)
    if limit_error is not None:
        return {"success": False, **limit_error}
    return await _create_outbox_row(
        account_id=account_id, kind="send", to=to, subject=subject, body_text=body_text,
        cc=cc, bcc=bcc, in_reply_to=in_reply_to, references=references, identity_id=identity_id,
        attachments=decoded_attachments or None, idempotency_key=idempotency_key,
    )


@mcp.tool(
    name="draft_mail",
    annotations={
        "title": "Draft Mail",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
async def draft_mail(
    account_id: str,
    to: list[str],
    subject: str,
    body_text: str,
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    in_reply_to: str | None = None,
    references: list[str] | None = None,
    identity_id: str | None = None,
    attachments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Save a draft to the account's Drafts folder without sending it.

    Args:
        account_id: Account UUID
        to: Recipient email addresses
        subject: Message subject
        body_text: Plain text body
        cc: CC addresses, optional
        bcc: BCC addresses, optional
        in_reply_to: Message-ID header of the message being replied to, optional
        references: Full References chain for threading, optional
        identity_id: Identity UUID to draft as, optional -- falls back to the
            account's default identity, or its imap_user if it has none
        attachments: [{"filename": str, "content_type": str | None,
            "data_base64": str}, ...], optional -- see send_mail

    Returns:
        {"success": bool, "outbox_id": str, "status": str}, or
        {"success": False, "error": str} on a bad attachment or identity_id
    """
    decoded_attachments = _decode_attachments(attachments)
    if isinstance(decoded_attachments, dict):
        return {"success": False, **decoded_attachments}
    limit_error = _check_attachment_limits(decoded_attachments)
    if limit_error is not None:
        return {"success": False, **limit_error}
    return await _create_outbox_row(
        account_id=account_id, kind="draft", to=to, subject=subject, body_text=body_text,
        cc=cc, bcc=bcc, in_reply_to=in_reply_to, references=references, identity_id=identity_id,
        attachments=decoded_attachments or None,
    )


def _decode_attachments(
    attachments: list[dict[str, Any]] | None,
) -> list[tuple[str, str | None, bytes]] | dict[str, Any]:
    """Base64-decode a caller's attachment list into insert_outbox's own
    tuple shape, or an {"error": ...} dict on the first bad entry -- the
    MCP server is reached over HTTP with no access to the caller's
    filesystem, so content travels as base64 rather than a path the way
    the REST outbox endpoint's own multipart upload does.

    Whitespace is stripped before decoding: coreutils' own `base64` and
    Python's `base64.encodebytes` both wrap their output at 76 columns,
    and validate=True rejects a newline as "invalid" rather than as the
    line wrapping it is. The size limit is checked on the encoded length,
    before decoding -- base64 expands the original by ~4/3, so this is
    what actually bounds the buffer decoding would otherwise allocate,
    the same reasoning _read_capped_attachment in api/outbox.py applies
    to its own streamed upload."""
    limits = get_config().outbox
    decoded: list[tuple[str, str | None, bytes]] = []
    for att in attachments or []:
        filename = att.get("filename") or "attachment"
        try:
            raw = att["data_base64"]
        except KeyError as exc:
            return {"error": f"Invalid attachment: {exc}"}
        if not isinstance(raw, str):
            return {"error": f"Attachment '{filename}': data_base64 must be a string"}
        stripped = "".join(raw.split())
        if len(stripped) * 3 // 4 > limits.max_attachment_bytes:
            return {"error": f"Attachment '{filename}' exceeds the size limit"}
        try:
            data = base64.b64decode(stripped, validate=True)
        except binascii.Error as exc:
            return {"error": f"Invalid attachment: {exc}"}
        content_type = att.get("content_type")
        if content_type is not None and not isinstance(content_type, str):
            return {"error": f"Attachment '{filename}': content_type must be a string or null"}
        decoded.append((filename, content_type, data))
    return decoded


def _check_attachment_limits(
    attachments: Sequence[tuple[str, str | None, bytes]],
) -> dict[str, Any] | None:
    """The same caps config/config.yaml's outbox section documents and
    the REST outbox endpoint enforces while reading its upload -- applied
    here in one pass since these attachments are already fully in memory
    by the time reply_mail sees them, rather than streamed."""
    limits = get_config().outbox
    if len(attachments) > limits.max_attachments:
        return {
            "error": (
                f"{len(attachments)} attachments exceeds the limit of {limits.max_attachments}"
            ),
        }
    total = 0
    for filename, _content_type, data in attachments:
        if len(data) > limits.max_attachment_bytes:
            return {"error": f"Attachment '{filename}' exceeds the size limit"}
        total += len(data)
    if total > limits.max_attachments_total_bytes:
        return {"error": "Attachments exceed the total size limit for one message"}
    return None


@mcp.tool(
    name="reply_mail",
    annotations={
        "title": "Reply To Mail",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": True,
    },
)
@_refuses_foreign("success")
async def reply_mail(
    mail_id: str,
    mode: str,
    body_text: str,
    to: list[str] | None = None,
    cc: list[str] | None = None,
    attachments: list[dict[str, Any]] | None = None,
    send: bool = False,
    identity_id: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """
    Reply, reply-all or forward, without hand-assembling threading
    headers, recipients, subject or the quoted original -- send_mail and
    draft_mail's account_id/to/subject/in_reply_to/references still exist
    for a message that isn't a reply to anything; this derives all of
    that from the message being replied to instead.

    Defaults to a draft (send=False): the recommended flow is to compose
    the reply here and let the person review and press Send themselves in
    the web UI's Drafts, where this reopens as an ordinary reply --
    threaded, with the original quoted the same way a reply built in the
    browser is. Pass send=True to send it immediately instead, exactly
    like send_mail (irreversible once accepted, goes at once).

    mode="forward" carries the original message's own attachments along
    automatically, the same as the web UI's Forward button; reply and
    reply_all never do, since nothing about replying implies resending
    whatever arrived with the original.

    Args:
        mail_id: The message UUID being replied to or forwarded
        mode: "reply" (to the sender/Reply-To only), "reply_all" (that
            plus every other To/Cc recipient, this account's own
            addresses excluded), or "forward" (no recipients derived at
            all -- pass to)
        body_text: The reply's own plain-text body, written above the
            quoted original
        to: Recipients. For reply/reply_all, added to whatever the
            original's own headers already derive (deduplicated) rather
            than replacing them; for forward, nothing is derived, so this
            is the whole recipient list
        cc: Cc addresses, added the same way as to -- reply_all's own
            derived Cc already covers the original's other recipients;
            reply and forward derive none
        attachments: [{"filename": str, "content_type": str | None,
            "data_base64": str}, ...], optional, in addition to whatever
            mode="forward" already carries along
        send: Send immediately (default False -- saves to Drafts instead)
        identity_id: Identity UUID to send/draft as, optional -- falls
            back to whichever of the account's identities the original
            was addressed to, then the account's default identity, then
            its imap_user
        idempotency_key: A UUID generated once per message, optional --
            only meaningful with send=True; see send_mail

    Returns:
        On success, {"success": bool, "outbox_id": str, "status": str,
        "to": list[str], "cc": list[str], "subject": str} -- to/cc/subject
        are what was actually derived and sent/drafted, since most of
        them were never given by the caller. {"success": False, "error":
        str} on a bad mail_id, mode, identity_id or attachment, a
        truncated source message (see below), or a send with no
        recipient at all.
    """
    if mode not in ("reply", "reply_all", "forward"):
        return {"success": False, "error": "mode must be one of: reply, reply_all, forward"}

    try:
        mail_uuid = uuid.UUID(mail_id)
    except ValueError as exc:
        return {"success": False, **_endpoint_error(exc)}

    decoded_attachments = _decode_attachments(attachments)
    if isinstance(decoded_attachments, dict):
        return {"success": False, **decoded_attachments}

    db = get_db_connection()
    scope = await current_scope()
    async with db.session() as session:
        await ensure_message_access(session, scope, mail_uuid)
        source: Message | GlacierMessage | None = await session.get(Message, mail_uuid)
        if source is None:
            glacier_result = await session.execute(
                select(GlacierMessage).where(
                    GlacierMessage.id == mail_uuid, GlacierMessage.visible_at.is_not(None),
                )
            )
            source = glacier_result.scalar_one_or_none()
        if source is None:
            return {"success": False, "error": "Message not found"}
        if source.is_truncated:
            # Per the consumer contract: body_text/body_html and every
            # attachment were never fetched from IMAP at all for a
            # message this large, and stay NULL/empty forever -- not
            # "not yet fetched". Replying would quote nothing, and
            # forwarding would carry along empty, zero-byte attachments
            # while reporting success.
            return {
                "success": False,
                "error": (
                    "This message was too large to fetch in full (is_truncated) -- its body "
                    "and attachments were never retrieved, so it cannot be replied to or "
                    "forwarded."
                ),
            }
        account = await session.get(Account, source.account_id)
        identities = list(
            (
                await session.execute(
                    select(Identity).where(Identity.account_id == source.account_id)
                )
            )
            .scalars()
            .all()
        )

    try:
        quote = await _get_message_quote(source.id)
    except HTTPException as exc:
        return {"success": False, **_endpoint_error(exc)}

    draft: ReplyDraft | ForwardDraft
    if mode == "forward":
        from mail_verdict.database.repository import list_attachments_for_mails

        draft = derive_forward(source)
        recipients_to = merge_addresses([], to)
        recipients_cc = merge_addresses([], cc, exclude=recipients_to)
        async with db.session() as attachment_session:
            source_attachments = (
                await list_attachments_for_mails(
                    attachment_session, [source.id], with_data=True,
                )
            )[source.id]
        outbox_attachments = [
            (a.filename or "attachment", a.content_type, a.data or b"") for a in source_attachments
        ] + decoded_attachments
        in_reply_to: str | None = None
        references: list[str] | None = None
    else:
        own_addresses = [account.imap_user, *[i.email for i in identities]] if account else []
        reply_draft = derive_reply(source, own_addresses, mode)  # type: ignore[arg-type]
        draft = reply_draft
        recipients_to = merge_addresses(reply_draft.to, to)
        recipients_cc = merge_addresses(reply_draft.cc, cc, exclude=recipients_to)
        outbox_attachments = decoded_attachments
        in_reply_to = reply_draft.in_reply_to
        references = reply_draft.references

    limit_error = _check_attachment_limits(outbox_attachments)
    if limit_error is not None:
        return {"success": False, **limit_error}

    resolved_identity_id = identity_id
    if resolved_identity_id is None:
        matched = match_identity(
            [*(source.to_addrs or []), *(source.cc_addrs or [])], identities,
        )
        resolved_identity_id = str(matched) if matched else None

    quote_wrapper = build_quote_wrapper_html(quote.html, draft.attribution)
    body_html = sanitize_outbound_html(
        restore_remote_images(f"{authored_body_html(body_text)}{quote_wrapper}")
    )

    result = await _create_outbox_row(
        account_id=str(source.account_id),
        kind="send" if send else "draft",
        to=recipients_to,
        subject=draft.subject,
        body_text=f"{body_text}{draft.quoted_text}",
        cc=recipients_cc or None,
        body_html=body_html,
        in_reply_to=in_reply_to,
        references=references,
        identity_id=resolved_identity_id,
        attachments=outbox_attachments or None,
        idempotency_key=idempotency_key,
    )
    if result.get("success"):
        result = {**result, "to": recipients_to, "cc": recipients_cc, "subject": draft.subject}
    return result


@mcp.tool(
    name="get_stats",
    annotations={
        "title": "Get Spam Detection Stats",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
@_refuses_foreign()
async def get_stats(account_id: str | None = None) -> dict[str, Any]:
    """
    Get spam detection statistics over the caller's own accounts.

    Args:
        account_id: Optional account UUID to scope stats to one account

    Returns:
        Totals and accuracy across verdicts (total_verdicts, spam_count,
        ham_count, false_positives, false_negatives, accuracy, fp_rate, fn_rate)
    """
    from mail_verdict.spam.metrics import SpamMetrics

    db = get_db_connection()
    metrics = SpamMetrics(db)
    scope = await current_scope()

    if account_id:
        account_uuid = uuid.UUID(account_id)
        scope.require_account(account_uuid)
        stats = await metrics.get_stats(account_uuid)
        return {
            "total_verdicts": stats.total_verdicts,
            "spam_count": stats.spam_count,
            "ham_count": stats.ham_count,
            "false_positives": stats.false_positives,
            "false_negatives": stats.false_negatives,
            "accuracy": stats.accuracy,
            "fp_rate": stats.fp_rate,
            "fn_rate": stats.fn_rate,
        }

    account_ids = sorted(scope.account_ids)

    totals: dict[str, int | float] = {
        "total_verdicts": 0,
        "spam_count": 0,
        "ham_count": 0,
        "false_positives": 0,
        "false_negatives": 0,
    }
    accuracy_values: list[float] = []

    for aid in account_ids:
        stats = await metrics.get_stats(aid)
        totals["total_verdicts"] += stats.total_verdicts
        totals["spam_count"] += stats.spam_count
        totals["ham_count"] += stats.ham_count
        totals["false_positives"] += stats.false_positives
        totals["false_negatives"] += stats.false_negatives
        if stats.total_verdicts > 0:
            accuracy_values.append(stats.accuracy)

    totals["accuracy"] = sum(accuracy_values) / len(accuracy_values) if accuracy_values else 1.0
    return totals


@mcp.tool(
    name="semantic_search_mail",
    annotations={
        "title": "Semantic Search Mail",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def semantic_search_mail(
    query: str,
    account_id: str | None = None,
    limit: int = 20,
    received_after: str | None = None,
    received_before: str | None = None,
) -> dict[str, Any]:
    """
    Find mail by meaning rather than exact words -- "that email about the
    conference I said I might attend" finds it even with none of those
    words in the message. Complements search_mail: use search_mail for a
    known sender or an exact phrase, this for a half-remembered topic.

    Args:
        query: What to search for, in plain language
        account_id: Optional account UUID to scope the search to one account
        limit: Max results, 1-100 (default 20)
        received_after: Only mail received at or after this ISO 8601 time
            (a time without an offset is read as UTC); the likely/less
            likely tiers are drawn within this window
        received_before: Only mail received at or before this ISO 8601 time

    Returns:
        results: message summaries, each with a tier: 1 for a likely match,
        2 for a less likely one (see embeddings/search.py). Tier 1 comes
        first, each tier newest first -- up to limit, and fewer when the
        query has fewer matches. Only messages already encoded with the
        model currently serving search are searched -- which lags the
        configured one during a re-embed -- see get_semantic_status for
        coverage. catching_up: as in search_mail
    """
    from mail_verdict.embeddings.service import search_by_meaning

    try:
        _model, page = await search_by_meaning(
            get_db_connection(), await current_scope(), query,
            MailFilter(
                uuid.UUID(account_id) if account_id else None,
                received_after=_parse_instant(received_after),
                received_before=_parse_instant(received_before),
            ),
        )
    except SearchUnavailable:
        return {"error": "search_unavailable"}
    return {
        "results": [
            {**_message_summary(hit.message, is_glacier=hit.message.is_glacier), "tier": hit.tier}
            for hit in page.hits[:limit]
        ],
        "catching_up": page.catching_up,
    }


@mcp.tool(
    name="get_semantic_status",
    annotations={
        "title": "Get Semantic Search Coverage",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def get_semantic_status(account_id: str | None = None) -> dict[str, Any]:
    """
    Coverage of the semantic search index -- how much of the caller's own
    mail has a vector under the currently configured model.

    Args:
        account_id: Optional account UUID to scope to one account

    Returns:
        model, in_scope, encoded, pending, failed, coverage (0-1)
    """
    from mail_verdict.embeddings.repository import EmbeddingRepository
    from mail_verdict.settings.service import get_settings_service

    settings = get_settings_service().get("semantic")
    model = str(settings["model"])
    account_ids = (await current_scope()).narrow(uuid.UUID(account_id) if account_id else None)
    status = await EmbeddingRepository(get_db_connection()).status(
        model=model, account_ids=account_ids,
    )
    return {
        "model": status.model, "in_scope": status.in_scope, "encoded": status.encoded,
        "pending": status.pending, "failed": status.failed, "coverage": status.coverage,
    }


@mcp.tool(
    name="list_calendars",
    annotations={
        "title": "List Calendars",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def list_calendars() -> list[dict[str, Any]] | dict[str, Any]:
    """
    List every calendar across every DAV account.

    Returns:
        List of calendars with id, display_name, dav_account_name, color,
        is_visible, read_only, identity_id, intake, supported_components,
        total_count -- or {"error": ...} if calendars are unsupported
    """
    try:
        calendars = await _list_calendars(await current_scope())
    except HTTPException as exc:
        return _endpoint_error(exc)
    return [c.model_dump(mode="json") for c in calendars]


@mcp.tool(
    name="list_events",
    annotations={
        "title": "List Calendar Events",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def list_events(
    month: str, calendar_ids: str | None = None,
) -> list[dict[str, Any]] | dict[str, Any]:
    """
    List every event instance in one calendar-month window, recurring
    series expanded, across every enabled calendar unless calendar_ids
    narrows it.

    Args:
        month: The window to list, "YYYY-MM"
        calendar_ids: Optional comma-separated calendar UUIDs to scope to

    Returns:
        List of event instances (see get_event for the shape), or
        {"error": ...} on an invalid month or an unsupported server
    """
    try:
        result = await _list_calendar_events(
            month, calendar_ids, scope=await current_scope(),
        )
    except HTTPException as exc:
        return _endpoint_error(exc)
    return [e.model_dump(mode="json") for e in result.events]


@mcp.tool(
    name="search_events",
    annotations={
        "title": "Search Calendar Events",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def search_events(
    query: str | None = None, attendee: str | None = None, limit: int = 25,
    cursor: str | None = None,
) -> dict[str, Any]:
    """
    Search events in every year and every enabled calendar, hidden ones
    included: text in a title, place, notes, a guest's or the organizer's
    name or address, and/or an address taking part as a guest or the
    organizer. One hit per event -- a series as its next occurrence, or its
    last when it has ended -- upcoming ones nearest first, then past ones
    newest first, each saying where it matched.

    Args:
        query: Text to find, case and spacing ignored
        attendee: An email address that must be a guest or the organizer
        limit: Hits per page, 1-100
        cursor: The previous answer's next_cursor, to read on

    Returns:
        {"hits": [...], "next_cursor": ..., "truncated": ...} (open one hit
        with get_event and its object_id and recurrence_id), or
        {"error": ...} without a query or attendee, or on an unsupported server
    """
    try:
        result = await _search_calendar_events(
            q=query, attendee=[attendee] if attendee else None, from_=None, to=None, tz=None,
            limit=max(1, min(limit, 100)), cursor=cursor, scope=await current_scope(),
        )
    except HTTPException as exc:
        return _endpoint_error(exc)
    return result.model_dump(mode="json")


@mcp.tool(
    name="get_event",
    annotations={
        "title": "Get Calendar Event",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def get_event(event_id: str, recurrence_id: str | None = None) -> dict[str, Any]:
    """
    Get one event instance -- the master, or one named occurrence of a
    recurring series.

    Args:
        event_id: Event UUID (see list_events)
        recurrence_id: Occurrence to fetch, or omit for the master

    Returns:
        summary, dtstart, dtend, all_day, location, description, status,
        sequence, organizer, attendees, own partstat, rrule expressed as
        is_recurring/is_exception, and read_only -- or {"error": ...}
    """
    try:
        instance = await _get_calendar_event(
            uuid.UUID(event_id), recurrence_id, await current_scope(),
        )
    except HTTPException as exc:
        return _endpoint_error(exc)
    return instance.model_dump(mode="json")


def _event_reminders(reminders: list[dict[str, Any]] | None) -> list[EventReminder] | None:
    if reminders is None:
        return None
    return [
        EventReminder(offset_minutes=r.get("offset_minutes"), at=r.get("at"))
        for r in reminders
    ]


@mcp.tool(
    name="create_event",
    annotations={
        "title": "Create Calendar Event",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
async def create_event(
    calendar_id: str,
    summary: str,
    dtstart: str,
    dtend: str,
    all_day: bool = False,
    location: str | None = None,
    description: str | None = None,
    rrule: str | None = None,
    tz: str | None = None,
    attendee_emails: list[str] | None = None,
    reminders: list[dict[str, Any]] | None = None,
    transparency: str | None = None,
    uid: str | None = None,
) -> dict[str, Any]:
    """
    Create an event. With attendees, the calendar needs a linked identity
    -- MailVerdict sends the invitations itself over its outbox rather
    than the server's own scheduling engine.

    Args:
        calendar_id: Calendar UUID to create the event in (see list_calendars)
        summary: Event title
        dtstart: Start time, ISO 8601 (a bare date if all_day)
        dtend: End time, ISO 8601, exclusive if all_day
        all_day: Whether dtstart/dtend are dates rather than datetimes
        location: Location text, optional
        description: Description text, optional
        rrule: A raw RRULE value (e.g. "FREQ=WEEKLY;INTERVAL=2;COUNT=6" or
            "FREQ=DAILY;UNTIL=20261231T000000Z") -- the full RFC 5545
            vocabulary, not a fixed preset
        tz: An IANA zone name (e.g. "Europe/Berlin") to bind dtstart/dtend
            to, so the stored event carries a named zone rather than only
            a fixed UTC offset -- correct across a DST change a fixed
            offset is not. dtstart/dtend's own wall-clock reading is kept;
            only the zone they resolve against changes. Not valid with
            all_day, which has no time-of-day to bind
        attendee_emails: Email addresses to invite, optional
        reminders: [{"offset_minutes": int, "at": None} | {"offset_minutes":
            None, "at": str}, ...], optional -- exactly one of the two set
            per entry. offset_minutes follows iCalendar's own sign
            convention (negative before the start, positive after);
            omitting this leaves the calendar's own default reminder
            (if any) to apply instead
        transparency: "opaque" (busy, the default) or "transparent"
            (free) -- whether this event blocks free/busy time, optional
        uid: Your own stable identifier for the event, optional (letters,
            digits and `._@:+=-`, at most 200). With it the call is
            idempotent in that calendar: an event already holding the uid is
            returned as it is, never duplicated -- safe to repeat after a
            timeout

    Returns:
        The created event instance, or {"error": ...} on failure -- e.g.
        attendees given but the calendar has no linked identity, or an
        unrecognised tz
    """
    request = EventCreateRequest(
        calendar_id=calendar_id,  # type: ignore[arg-type]
        uid=uid,
        summary=summary, dtstart=dtstart, dtend=dtend,  # type: ignore[arg-type]
        all_day=all_day, location=location, description=description, rrule=rrule, tz=tz,
        attendees=(
            [EventAttendeeIn(email=e) for e in attendee_emails] if attendee_emails else None
        ),
        reminders=_event_reminders(reminders),
        transparency=transparency,  # type: ignore[arg-type]
    )
    try:
        instance = await _create_calendar_event(request, await current_scope())
    except HTTPException as exc:
        return _endpoint_error(exc)
    return instance.model_dump(mode="json")


@mcp.tool(
    name="update_event",
    annotations={
        "title": "Update Calendar Event",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def update_event(
    event_id: str,
    calendar_id: str | None = None,
    summary: str | None = None,
    dtstart: str | None = None,
    dtend: str | None = None,
    all_day: bool | None = None,
    location: str | None = None,
    description: str | None = None,
    rrule: str | None = None,
    scope: str = "all",
    recurrence_id: str | None = None,
    reminders: list[dict[str, Any]] | None = None,
    transparency: str | None = None,
) -> dict[str, Any]:
    """
    Edit an event. Fields left unset are unchanged. scope="all" edits the
    whole series (or the only edit path for a non-recurring event);
    scope="this" edits one occurrence without touching the others and
    needs recurrence_id; scope="following" is not implemented and is
    refused. An event this identity organizes with attendees sends an
    updated invitation.

    Args:
        event_id: Event UUID to edit
        calendar_id: Move the event to a different calendar, optional
        summary: New title, optional
        dtstart: New start time, ISO 8601, optional
        dtend: New end time, ISO 8601, optional
        all_day: New all_day flag, optional
        location: New location text, optional
        description: New description text, optional
        rrule: New raw RRULE value, or "" to remove recurrence -- scope="all" only
        scope: "this" or "all" (default)
        recurrence_id: Required with scope="this"
        reminders: New whole list of [{"offset_minutes": int, "at": None}
            | {"offset_minutes": None, "at": str}, ...], replacing every
            existing reminder -- pass an empty list to remove them all,
            omit to leave unchanged
        transparency: New "opaque" (busy) or "transparent" (free), optional

    Returns:
        The updated event instance, or {"error": ...} on failure
    """
    request = EventUpdateRequest(
        calendar_id=calendar_id,  # type: ignore[arg-type]
        summary=summary, dtstart=dtstart, dtend=dtend,  # type: ignore[arg-type]
        all_day=all_day, location=location, description=description, rrule=rrule,
        scope=scope,  # type: ignore[arg-type]
        recurrence_id=recurrence_id,
        reminders=_event_reminders(reminders),
        transparency=transparency,  # type: ignore[arg-type]
    )
    try:
        instance = await _update_calendar_event(
            uuid.UUID(event_id), request, await current_scope(),
        )
    except HTTPException as exc:
        return _endpoint_error(exc)
    return instance.model_dump(mode="json")


@mcp.tool(
    name="delete_event",
    annotations={
        "title": "Delete Calendar Event",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def delete_event(
    event_id: str, scope: str | None = None, recurrence_id: str | None = None,
) -> dict[str, Any]:
    """
    Delete an event. scope="all" (default, or the only path for a
    non-recurring event) removes it from the calendar; scope="this"
    cancels that one occurrence instead, since the series still exists
    for every other occurrence. An event this identity organizes with
    attendees sends a cancellation first.

    Args:
        event_id: Event UUID to delete
        scope: "this" or "all" (default); "following" is refused
        recurrence_id: Required with scope="this"

    Returns:
        {"success": true, "mailed": {"cancelled": [address, ...], ...}}, or
        {"success": false, "error": str} on failure
    """
    request = (
        EventDeleteRequest(scope=scope, recurrence_id=recurrence_id)  # type: ignore[arg-type]
        if scope is not None or recurrence_id is not None
        else None
    )
    try:
        deleted = await _delete_calendar_event(uuid.UUID(event_id), request, await current_scope())
    except HTTPException as exc:
        return {"success": False, **_endpoint_error(exc)}
    return {"success": True, "mailed": deleted.mailed.model_dump(mode="json")}


@mcp.tool(
    name="respond_to_event",
    annotations={
        "title": "Respond To Calendar Invitation",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def respond_to_event(
    event_id: str,
    identity_id: str,
    partstat: str,
    comment: str | None = None,
    recurrence_id: str | None = None,
) -> dict[str, Any]:
    """
    Accept, decline or tentatively accept an invitation: updates this
    identity's own attendance status immediately, and sends the reply
    over its outbox.

    Args:
        event_id: Event UUID
        identity_id: Identity UUID responding (must be an attendee)
        partstat: "accepted", "declined" or "tentative"
        comment: Optional comment included in the reply
        recurrence_id: Required to respond to one occurrence of a series

    Returns:
        The updated event instance, or {"error": ...} on failure
    """
    request = RespondRequest(
        identity_id=identity_id,  # type: ignore[arg-type]
        partstat=partstat,  # type: ignore[arg-type]
        comment=comment, recurrence_id=recurrence_id,
    )
    try:
        instance = await _respond_to_calendar_event(
            uuid.UUID(event_id), request, await current_scope(),
        )
    except HTTPException as exc:
        return _endpoint_error(exc)
    return instance.model_dump(mode="json")


@mcp.tool(
    name="list_addressbooks",
    annotations={
        "title": "List Address Books",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def list_addressbooks() -> list[dict[str, Any]] | dict[str, Any]:
    """
    List every address book across every DAV account.

    Returns:
        List of address books with id, display_name, dav_account_name,
        read_only, total_count -- or {"error": ...} if unsupported
    """
    try:
        addressbooks = await _list_addressbooks(await current_scope())
    except HTTPException as exc:
        return _endpoint_error(exc)
    return [a.model_dump(mode="json") for a in addressbooks]


@mcp.tool(
    name="list_contacts",
    annotations={
        "title": "List Contacts",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def list_contacts(
    addressbook_id: str | None = None, q: str | None = None, limit: int = 50,
) -> list[dict[str, Any]] | dict[str, Any]:
    """
    List contacts, optionally scoped to one address book or filtered by a
    text query. Always paged -- an address book can hold thousands of rows.

    Args:
        addressbook_id: Optional address book UUID to scope to
        q: Optional text filter over name and email
        limit: Max results, 1-200 (default 50)

    Returns:
        List of contacts (see get_contact for the shape), or
        {"error": ...} if unsupported
    """
    try:
        result = await _list_contacts(
            addressbook_id=uuid.UUID(addressbook_id) if addressbook_id else None,
            q=q, limit=min(limit, 200), cursor=None, scope=await current_scope(),
        )
    except HTTPException as exc:
        return _endpoint_error(exc)
    return [c.model_dump(mode="json") for c in result.contacts]


@mcp.tool(
    name="search_contacts",
    annotations={
        "title": "Search Contacts",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def search_contacts(q: str) -> list[dict[str, Any]] | dict[str, Any]:
    """
    Find contacts by name or email -- one row per email address, matching
    what the compose autocomplete searches.

    Args:
        q: Search text, at least one character

    Returns:
        List of {contact_id, name, email, source}, or {"error": ...}
    """
    try:
        hits = await _search_contacts(q, await current_scope())
    except HTTPException as exc:
        return _endpoint_error(exc)
    return [h.model_dump(mode="json") for h in hits]


@mcp.tool(
    name="get_contact",
    annotations={
        "title": "Get Contact",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def get_contact(contact_id: str) -> dict[str, Any]:
    """
    Get full contact detail, parsed from the stored vCard.

    Args:
        contact_id: Contact UUID

    Returns:
        summary, emails, organization, title, phones, addresses,
        birthday, urls, notes, categories, photo -- or {"error": ...}
        if not found
    """
    try:
        contact = await _get_contact(uuid.UUID(contact_id), await current_scope())
    except HTTPException as exc:
        return _endpoint_error(exc)
    return contact.model_dump(mode="json")


def _contact_emails(emails: list[dict[str, Any]] | None) -> list[ContactEmailIO]:
    return [ContactEmailIO(email=e["email"], type=e.get("type")) for e in emails or []]


def _contact_phones(phones: list[dict[str, Any]] | None) -> list[ContactPhoneIO]:
    return [ContactPhoneIO(number=p["number"], type=p.get("type")) for p in phones or []]


def _contact_addresses(addresses: list[dict[str, Any]] | None) -> list[ContactAddressIO]:
    return [ContactAddressIO(label=a.get("label"), text=a["text"]) for a in addresses or []]


@mcp.tool(
    name="create_contact",
    annotations={
        "title": "Create Contact",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
async def create_contact(
    addressbook_id: str,
    summary: str,
    emails: list[dict[str, Any]] | None = None,
    organization: str | None = None,
    title: str | None = None,
    phones: list[dict[str, Any]] | None = None,
    addresses: list[dict[str, Any]] | None = None,
    birthday: str | None = None,
    urls: list[str] | None = None,
    notes: str | None = None,
    categories: list[str] | None = None,
) -> dict[str, Any]:
    """
    Create a contact in an address book.

    Args:
        addressbook_id: Address book UUID (see list_addressbooks)
        summary: Display name
        emails: [{"email": str, "type": str | None}, ...], optional
        organization: Organization name, optional
        title: Job title, optional
        phones: [{"number": str, "type": str | None}, ...], optional
        addresses: [{"label": str | None, "text": str}, ...], optional
        birthday: Birthday, optional
        urls: Websites, optional
        notes: Free text notes, optional
        categories: Tags, optional

    Returns:
        The created contact, or {"error": ...} on failure
    """
    request = ContactCreateRequest(
        addressbook_id=addressbook_id,  # type: ignore[arg-type]
        summary=summary, emails=_contact_emails(emails), organization=organization, title=title,
        phones=_contact_phones(phones), addresses=_contact_addresses(addresses),
        birthday=birthday, urls=urls or [], notes=notes, categories=categories or [],
    )
    try:
        contact = await _create_contact(request, await current_scope())
    except HTTPException as exc:
        return _endpoint_error(exc)
    return contact.model_dump(mode="json")


@mcp.tool(
    name="update_contact",
    annotations={
        "title": "Update Contact",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def update_contact(
    contact_id: str,
    summary: str | None = None,
    emails: list[dict[str, Any]] | None = None,
    organization: str | None = None,
    title: str | None = None,
    phones: list[dict[str, Any]] | None = None,
    addresses: list[dict[str, Any]] | None = None,
    birthday: str | None = None,
    urls: list[str] | None = None,
    notes: str | None = None,
    categories: list[str] | None = None,
) -> dict[str, Any]:
    """
    Edit a contact. Every field given is a full replacement of that
    property -- e.g. giving emails replaces the whole email list, it does
    not append to it. Fields left unset are unchanged.

    Args:
        contact_id: Contact UUID
        summary: New display name, optional
        emails: New [{"email": str, "type": str | None}, ...], optional
        organization: New organization name, optional
        title: New job title, optional
        phones: New [{"number": str, "type": str | None}, ...], optional
        addresses: New [{"label": str | None, "text": str}, ...], optional
        birthday: New birthday, optional
        urls: New websites, optional
        notes: New free text notes, optional
        categories: New tags, optional

    Returns:
        The updated contact, or {"error": ...} on failure
    """
    # update_contact's own endpoint reads request.model_dump(exclude_unset=True)
    # -- a field passed explicitly as None here would still count as "set"
    # and be read back as "clear this field", not "leave it unchanged". Only
    # fields actually given are included, exactly as mark_mail does above.
    fields: dict[str, Any] = {}
    if summary is not None:
        fields["summary"] = summary
    if emails is not None:
        fields["emails"] = _contact_emails(emails)
    if organization is not None:
        fields["organization"] = organization
    if title is not None:
        fields["title"] = title
    if phones is not None:
        fields["phones"] = _contact_phones(phones)
    if addresses is not None:
        fields["addresses"] = _contact_addresses(addresses)
    if birthday is not None:
        fields["birthday"] = birthday
    if urls is not None:
        fields["urls"] = urls
    if notes is not None:
        fields["notes"] = notes
    if categories is not None:
        fields["categories"] = categories
    request = ContactUpdateRequest(**fields)
    try:
        contact = await _update_contact(
            uuid.UUID(contact_id), request, await current_scope(),
        )
    except HTTPException as exc:
        return _endpoint_error(exc)
    return contact.model_dump(mode="json")


@mcp.tool(
    name="delete_contact",
    annotations={
        "title": "Delete Contact",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def delete_contact(contact_id: str) -> dict[str, Any]:
    """
    Delete a contact.

    Args:
        contact_id: Contact UUID

    Returns:
        {"success": bool, "error": str} on failure
    """
    try:
        await _delete_contact(uuid.UUID(contact_id), await current_scope())
    except HTTPException as exc:
        return {"success": False, **_endpoint_error(exc)}
    return {"success": True}


@mcp.tool(
    name="list_orders",
    annotations={
        "title": "List Orders",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def list_orders(
    state: str = "all", limit: int = 50, kind: str = "all",
) -> list[dict[str, Any]]:
    """
    List orders and tickets, newest activity first -- the register
    bundling every mail about one purchase, ticket or booking across
    every enabled account.

    Args:
        state: "all" or "open" (still expecting something to happen)
        limit: Max results, 1-500 (default 50)
        kind: "all", "ticket" (something to attend or ride on a date),
            "order" (goods or a one-off service handed over) or "other"
            (subscriptions, claims, service cases)

    Returns:
        List of orders: id, merchant, subject, status, title, is_open,
        is_favorite, is_sealed, open_set_by (ai/user/auto), expected_until,
        icon, summary_preview, kind, kind_set_by, event_start, event_end,
        timeline_date, first_mail_at, last_mail_at, first_activity_at,
        last_activity_at, mail_count, file_count, account_ids, text_stale,
        updated_at
    """
    try:
        result = await _list_orders(
            state=state, before=None, limit=min(max(limit, 1), 500), favorites=False, q=None,
            kind=kind, sort="activity", scope=await current_scope(),
        )
    except HTTPException as exc:
        return [_endpoint_error(exc)]
    return [item.model_dump(mode="json") for item in result.items]


@mcp.tool(
    name="get_order",
    annotations={
        "title": "Get Order",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def get_order(order_id: str) -> dict[str, Any]:
    """
    Get one order's full detail: title, markdown summary, key facts
    (numbers, dates, places, tracking links, codes), documents, and its
    mails in time order.

    Args:
        order_id: Order UUID (see list_orders)

    Returns:
        Everything list_orders returns for this order, plus summary,
        facts, mails and documents -- or {"error": ...}
    """
    try:
        detail = await _get_order(order_id=uuid.UUID(order_id), scope=await current_scope())
    except HTTPException as exc:
        return _endpoint_error(exc)
    return detail.model_dump(mode="json")

"""
Outbox API endpoints.

POST /api/outbox — send a message or save a draft; inserting an outbox row
  is the only way this application originates mail (there is no INSERT
  grant on messages -- see postimap/actions.py). JSON when there are no
  attachments, multipart/form-data (a "data" field holding the same JSON
  body, plus repeated "attachments" file fields) when there are.
  replaces_message_id edits or sends an existing draft in place, leaving
  no duplicate behind (requires PostIMAP >= 1.4.0). identity_id resolves
  through api/identities.py to the from_addr the row is actually written
  with, falling back to the account's default identity and then to
  accounts.imap_user (PostIMAP's own fallback) if it has none. body_html
  has any quoted image's display-only placeholder restored to a real URL
  (see core/image_sanitizer.py), then is passed through
  core/outbound_sanitizer.py before it reaches insert_outbox() -- the
  boundary that makes composed, pasted and quoted content safe to send --
  and requires body_text alongside it, since nothing derives a text/plain
  alternative from HTML on this producer's behalf. The MCP
  send_mail/draft_mail tools only ever accept body_text, so neither sees
  this path.

  A send (never a draft) with settings.outbox.undo_send_seconds above
  zero is staged in pending_sends instead of inserted immediately -- the
  response is a PendingSendResponse rather than an OutboxResponse, and the
  caller distinguishes the two by the presence of send_after. See
  outbox/pending.py.

  Staging belongs to this endpoint alone, deliberately. The undo window
  exists because a person just pressed Send and may want the few seconds
  back; nothing is watching one on behalf of the MCP send tool or the
  calendar's iTIP replies, so both of those insert an outbox row directly
  and go at once. Their own descriptions say so.

  A message is sent once, whatever the client does (outbox/submissions.py):
  a request repeating an earlier one's idempotency_key is answered with the
  row that one created and, in `repeated`, whether that row holds the mail
  this request carries; and a send naming a draft that another send is
  already carrying is refused with 409.
GET /api/outbox — list outbox rows, for the outbox/status view. A send
  still inside its undo window is listed alongside real outbox rows,
  represented with status="pending" and the same id create_outbox()
  returned -- so a caller following the id it was handed at acceptance
  finds it here whether or not the window has passed yet, and sees it
  turn into an ordinary sent/failed/dead row once it has (see
  outbox/pending.py).
GET /api/outbox/pending — list not-yet-sent, not-yet-cancelled staged sends,
  each with its attachments listed (no content)
POST /api/outbox/pending/{id}/cancel — cancel one before its window passes
GET /api/outbox/pending/{id}/attachments/{attachment_id} — one staged
  attachment's content, for Undo to re-attach to the composer it reopens
GET /api/outbox/{id} — one message that was given up, with its text, to open
  it in a composer again; 409 for one that was sent or may still go out
GET /api/outbox/{id}/attachments/{attachment_id} — one of its files
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, defer
from starlette.datastructures import UploadFile

from mail_verdict.alerts.resolve import announce_alerts_dismissed
from mail_verdict.api.deps import current_scope
from mail_verdict.api.events import get_event_ring
from mail_verdict.api.identities import resolve_send_from_addr
from mail_verdict.api.schemas import (
    OutboxAttachmentSummary,
    OutboxCreateRequest,
    OutboxResponse,
    PendingSendAttachmentSummary,
    PendingSendResponse,
    UnsentMessageResponse,
)
from mail_verdict.auth.scope import Scope
from mail_verdict.config import get_config
from mail_verdict.core.content_disposition import content_disposition
from mail_verdict.core.image_sanitizer import restore_remote_images
from mail_verdict.core.outbound_sanitizer import sanitize_outbound_html
from mail_verdict.core.sanitizer import rewrite_remote_images
from mail_verdict.database.connection import get_db_connection
from mail_verdict.database.models import (
    Message,
    Outbox,
    OutboxAttachment,
    PendingSend,
    PendingSendAttachment,
)
from mail_verdict.outbox.outcome import went_out_headline
from mail_verdict.outbox.pending import cancel_pending_send, list_pending_sends, stage_send
from mail_verdict.outbox.stalled import resolve_settled_stalled_alerts
from mail_verdict.outbox.submissions import (
    draft_send_in_flight,
    find_submission,
    fingerprint_of,
    record_submission,
)
from mail_verdict.postimap.actions import insert_outbox
from mail_verdict.postimap.contract import (
    read_postimap_info,
    supports_draft_edit,
    supports_inline_attachments,
)
from mail_verdict.seal.types import content_size
from mail_verdict.settings.service import get_settings_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/outbox", tags=["outbox"])

_AttachmentTuple = tuple[str, str | None, bytes, str | None]

# Read size for the chunked cap in _read_capped_attachment -- arbitrary,
# just small enough that an oversized upload is caught within a few reads
# rather than after the whole thing is buffered.
_ATTACHMENT_READ_CHUNK_BYTES = 1024 * 1024


async def _read_capped_attachment(value: UploadFile, max_bytes: int) -> bytes:
    """
    Read one upload, aborting as soon as it exceeds max_bytes.

    config/config.yaml documents this limit as enforced while the upload
    is being read, because the cost being bounded is memory -- a plain
    `await value.read()` followed by a length check buffers the entire
    file first, which bounds nothing for an attachment larger than the
    limit. Reading in chunks and stopping the moment the running total
    crosses max_bytes keeps that promise.

    Args:
        value: The uploaded file to read
        max_bytes: The per-attachment size limit (outbox.max_attachment_bytes)

    Returns:
        The attachment's bytes

    Raises:
        HTTPException: 413 if the upload exceeds max_bytes
    """
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await value.read(_ATTACHMENT_READ_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"Attachment '{value.filename}' exceeds the size limit",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def require_recipients(
    to: list[str] | None, cc: list[str] | None, bcc: list[str] | None,
) -> None:
    """A send addressed to nobody can never leave, so it is refused where
    it is offered rather than accepted and failed later -- a caller that
    got a success-shaped answer has no reason to look again. A draft is
    exempt: an address is exactly what a draft is still missing."""
    if any(addr.strip() for addrs in (to, cc, bcc) for addr in addrs or []):
        return
    raise HTTPException(
        status_code=400, detail="A send needs at least one recipient in to, cc or bcc.",
    )


async def _parse_request(
    request: Request,
) -> tuple[OutboxCreateRequest, list[_AttachmentTuple]]:
    """Parse either a JSON body or a multipart form into (payload, attachments).

    The body is validated here rather than through a declared parameter,
    because the same endpoint accepts JSON and multipart. FastAPI only turns a
    ValidationError into a 422 for bodies it binds itself, so validating by
    hand means catching it by hand -- otherwise a malformed field reaches the
    client as a 500, telling it the server is broken when its request was.
    """
    content_type = request.headers.get("content-type", "")

    if content_type.startswith("multipart/form-data"):
        form = await request.form()
        raw_data = form.get("data")
        if not isinstance(raw_data, str):
            raise HTTPException(status_code=400, detail="Missing 'data' field in multipart body")
        try:
            payload = OutboxCreateRequest.model_validate_json(raw_data)
        except ValidationError as exc:
            raise RequestValidationError(exc.errors()) from exc

        limits = get_config().outbox
        uploads = [v for v in form.getlist("attachments") if isinstance(v, UploadFile)]
        if len(uploads) > limits.max_attachments:
            raise HTTPException(
                status_code=413,
                detail=(
                    f"{len(uploads)} attachments exceeds the limit of "
                    f"{limits.max_attachments}"
                ),
            )

        # Aligned 1:1 with `uploads` by the client; missing or short is
        # padded with None (an ordinary, non-inline attachment) rather than
        # rejected -- the field is new and optional, and every existing
        # caller (the MCP tools never reach this branch at all, but a
        # hand-built multipart request predating this field is still
        # exactly as valid as it always was).
        content_ids = list(payload.inline_attachment_content_ids or [])[: len(uploads)]
        content_ids += [None] * (len(uploads) - len(content_ids))

        attachments: list[_AttachmentTuple] = []
        total = 0
        for value, content_id in zip(uploads, content_ids, strict=True):
            content = await _read_capped_attachment(value, limits.max_attachment_bytes)
            total += len(content)
            # Checked as the total grows rather than at the end: the point is
            # to stop reading, not to discover afterwards how much was read.
            if total > limits.max_attachments_total_bytes:
                raise HTTPException(
                    status_code=413,
                    detail="Attachments exceed the total size limit for one message",
                )
            attachments.append(
                (value.filename or "attachment", value.content_type, content, content_id),
            )
        return payload, attachments

    try:
        body = await request.json()
    except ValueError as exc:
        # A body that is not JSON at all is still the client's mistake, and
        # json() raises before any field is looked at -- so it needs its own
        # answer rather than falling through to the generic handler.
        raise HTTPException(status_code=400, detail=f"Body is not valid JSON: {exc}") from exc

    try:
        return OutboxCreateRequest.model_validate(body), []
    except ValidationError as exc:
        raise RequestValidationError(exc.errors()) from exc


@router.post("", response_model=None, status_code=201)
async def create_outbox(
    request: Request, scope: Scope = Depends(current_scope),
) -> OutboxResponse | PendingSendResponse:
    """
    Send a message or save a draft.

    A sent copy does not appear in Sent immediately -- it is transmitted
    over SMTP, appended to the account's Sent folder, and only lands in
    messages on that folder's next sync. This response is the outbox row
    to render meanwhile; its status transitions are evented over SSE as
    outbox.updated.

    A send with settings.outbox.undo_send_seconds above zero returns a
    PendingSendResponse instead -- distinguishable from OutboxResponse by
    the presence of send_after -- and is not yet in outbox at all; see
    stage_send() below.
    """
    payload, attachments = await _parse_request(request)
    scope.require_account(payload.account_id)
    user_id = scope.require_user()

    if payload.kind == "send":
        require_recipients(payload.to, payload.cc, payload.bcc)

    if payload.body_html and not payload.body_text:
        # Nodemailer does not derive a text/plain alternative from HTML on
        # its own, so a producer sending body_html with no body_text would
        # ship a message with no text alternative at all -- a bad citizen
        # for any client or filter that only reads the plain part. Every
        # producer is required to send both rather than this endpoint
        # deriving one on their behalf, which would be a second place
        # computing the same content.
        raise HTTPException(
            status_code=400, detail="body_text is required whenever body_html is set",
        )
    fingerprint = fingerprint_of(
        account_id=payload.account_id, identity_id=payload.identity_id, to=payload.to,
        cc=payload.cc, bcc=payload.bcc, subject=payload.subject, body_text=payload.body_text,
        body_html=payload.body_html, attachments=attachments,
    )
    db = get_db_connection()
    async with db.session() as session:
        # First, before anything that could answer differently the second
        # time: a repeat whose draft has since been superseded by the first
        # one's own send is still that same request, not a 404.
        if payload.idempotency_key is not None:
            repeat = await replay_submission(
                session, user_id, payload.idempotency_key, payload.kind, fingerprint,
            )
            if repeat is not None:
                return repeat

        info = await read_postimap_info(session)
        # An inline image needs a matching outbox_attachments.content_id,
        # which does not exist as a column before PostIMAP 1.7.0 -- an
        # older instance gets an ordinary, non-inline attachment instead
        # of a raw "column does not exist" error, and a cid: reference in
        # the composed HTML is dropped the same as any other cid: image
        # with nothing attached to resolve it, rather than left dangling.
        inline_attachments_ok = info is not None and supports_inline_attachments(info)
        if not inline_attachments_ok:
            attachments = [
                (filename, ctype, data, None) for filename, ctype, data, *_ in attachments
            ]

        # A quoted reply or forward may still carry the display-only
        # data-x-src/data-x-style placeholder the quote endpoint (api/mails.py)
        # rewrites remote images to, unrestored if the quoted sender was never
        # allowlisted -- restoring it here, on every outbox row regardless of
        # whether it is sent immediately or only saved as a draft, is what
        # keeps a quoted image reaching whoever this goes to, independent of
        # this account's own allowlist. sanitize_outbound_html has no
        # allowlist entry for either placeholder and would drop the image
        # outright rather than pass it through unrecognised.
        body_html = (
            sanitize_outbound_html(
                restore_remote_images(payload.body_html), allow_cid=inline_attachments_ok,
            )
            if payload.body_html
            else None
        )

        if payload.replaces_message_id is not None:
            if info is None or not supports_draft_edit(info):
                raise HTTPException(
                    status_code=501,
                    detail=(
                        "Editing or sending a draft in place requires PostIMAP "
                        f"service_version >= 1.4.0; the running instance reports "
                        f"{info.service_version if info else 'unknown'}."
                    ),
                )

            # The column carries a real foreign key onto messages, so an id
            # that resolves to nothing is a constraint violation at insert
            # time rather than a value PostIMAP ignores. Answer it as the
            # client error it is.
            superseded = await session.scalar(
                select(Message.account_id).where(
                    Message.id == payload.replaces_message_id,
                    Message.expunged_at.is_(None),
                )
            )
            if superseded is None:
                raise HTTPException(
                    status_code=404,
                    detail=(
                        f"No message {payload.replaces_message_id} to supersede; "
                        "it does not exist or has already been removed."
                    ),
                )
            if superseded != payload.account_id:
                raise HTTPException(
                    status_code=400,
                    detail="A draft can only be superseded within its own account.",
                )
            if payload.kind == "send" and await draft_send_in_flight(
                session, payload.replaces_message_id,
            ):
                raise HTTPException(
                    status_code=409,
                    detail="This draft is already being sent.",
                )

        from_addr = await resolve_send_from_addr(
            session, payload.account_id, payload.identity_id,
        )

        # Settings are only ever consulted for a send -- a draft has no
        # undo window to hold, so this stays untouched for a caller (a
        # bare FastAPI() mounting just this router, in tests among them)
        # that never initialised the settings service at all.
        undo_seconds = (
            get_settings_service().get_for_user("outbox", user_id).get("undo_send_seconds", 0)
            if payload.kind == "send"
            else 0
        )
        if payload.kind == "send" and undo_seconds > 0:
            pending = await stage_send(
                session,
                account_id=payload.account_id,
                from_addr=from_addr,
                to_addrs=payload.to or None,
                cc_addrs=payload.cc,
                bcc_addrs=payload.bcc,
                subject=payload.subject,
                body_text=payload.body_text,
                body_html=body_html,
                in_reply_to=payload.in_reply_to,
                references=payload.references,
                replaces_message_id=payload.replaces_message_id,
                attachments=attachments,
                undo_seconds=undo_seconds,
            )
            if payload.idempotency_key is not None:
                await record_submission(
                    session, user_id, payload.idempotency_key, payload.kind, pending.id,
                    fingerprint,
                )
            # PendingSend is MailVerdict's own staging table -- the real
            # outbox insert it eventually becomes fires outbox.updated via
            # PostIMAP's own trigger, but this row does not exist there
            # yet, so a second connected viewer of the outbox list never
            # sees it appear for the length of the undo window without a
            # push of our own. Reuses outbox.updated: the client's own
            # handler for it invalidates ["outbox"] and only acts further
            # on data.status/data.itip, both absent here.
            event_ring = get_event_ring()
            if event_ring is not None:
                await event_ring.add(
                    payload.account_id, "outbox.updated", {"id": str(pending.id)},
                )
            return (await _pending_send_responses(session, [pending]))[0]

        outbox = await insert_outbox(
            session,
            account_id=payload.account_id,
            kind=payload.kind,
            from_addr=from_addr,
            to_addrs=payload.to or None,
            cc_addrs=payload.cc,
            bcc_addrs=payload.bcc,
            subject=payload.subject,
            body_text=payload.body_text,
            body_html=body_html,
            in_reply_to=payload.in_reply_to,
            references=payload.references,
            replaces_message_id=payload.replaces_message_id,
            attachments=attachments,
        )
        if payload.idempotency_key is not None:
            await record_submission(
                session, user_id, payload.idempotency_key, payload.kind, outbox.id,
                fingerprint,
            )
        files = await _files_of(session, OutboxAttachment.outbox_id, [outbox.id])
        return _to_response(outbox, files.get(outbox.id, []))


async def _pending_send_responses(
    session: AsyncSession, rows: list[PendingSend],
) -> list[PendingSendResponse]:
    """
    Everything a client needs to reopen a composer on each row -- the undo
    banner's own reopen action reads these fields straight off the response
    rather than re-deriving them anywhere else.

    Attachments are listed without their bytes: the banner polls this list
    every second while a send is staged, and fetches each attachment's
    content (get_pending_attachment below) only when Undo actually reopens.
    """
    summaries: dict[uuid.UUID, list[PendingSendAttachmentSummary]] = {}
    if rows:
        result = await session.execute(
            select(
                PendingSendAttachment.id,
                PendingSendAttachment.pending_send_id,
                PendingSendAttachment.meta,
                content_size(PendingSendAttachment.data).label("size_bytes"),
            ).where(PendingSendAttachment.pending_send_id.in_([r.id for r in rows]))
        )
        for att in result:
            summaries.setdefault(att.pending_send_id, []).append(
                PendingSendAttachmentSummary(
                    id=att.id, filename=att.meta["filename"],
                    content_type=att.meta["content_type"], size_bytes=att.size_bytes,
                    content_id=att.meta["content_id"],
                )
            )
    return [
        PendingSendResponse(
            id=pending.id,
            account_id=pending.account_id,
            send_after=pending.send_after,
            created_at=pending.created_at,
            from_addr=pending.from_addr,
            to=list(pending.to_addrs) if pending.to_addrs else [],
            cc=list(pending.cc_addrs) if pending.cc_addrs else None,
            bcc=list(pending.bcc_addrs) if pending.bcc_addrs else None,
            subject=pending.subject,
            body_text=pending.body_text,
            body_html=_for_composing(pending.body_html),
            in_reply_to=pending.in_reply_to,
            references=list(pending.msg_references) if pending.msg_references else None,
            replaces_message_id=pending.replaces_message_id,
            cancelled_at=pending.cancelled_at,
            attachments=summaries.get(pending.id, []),
        )
        for pending in rows
    ]


def _for_composing(html: str | None) -> str | None:
    """A stored message's HTML for a composer, which draws it: a quoted mail's
    remote images wait behind the placeholder the quote endpoint uses, and
    sending puts their addresses back."""
    return rewrite_remote_images(html) if html else None


async def replay_submission(
    session: AsyncSession, user_id: uuid.UUID, idempotency_key: uuid.UUID, kind: str,
    fingerprint: str,
) -> OutboxResponse | PendingSendResponse | None:
    """
    The answer to a request repeating an earlier one's idempotency key: the
    row that one created, in whichever shape it has now -- still staged, or
    already in outbox under the same id (see outbox/pending.py) -- with
    `repeated` saying whether it is the mail this request carries. None when
    the key is new. The MCP send tool answers repeats through this too.

    Args:
        session: Active AsyncSession (caller commits)
        user_id: The user the key belongs to
        idempotency_key: The caller's key for this composed message
        kind: "send" or "draft", what this request asks for
        fingerprint: fingerprint_of() this request

    Returns:
        The earlier request's row, or None if there was none

    Raises:
        HTTPException: 409 if the key was used for a different kind, or for a
            send that was taken back and is no longer held
    """
    found = await find_submission(session, user_id, idempotency_key, fingerprint)
    if found is None:
        return None
    previous, same_mail = found
    repeated: Literal["same", "different"] = "same" if same_mail else "different"
    if previous.kind != kind:
        raise HTTPException(
            status_code=409,
            detail=(
                f"idempotency_key was already used for a {previous.kind}; "
                "a different kind needs a key of its own."
            ),
        )
    target_id = previous.target_id
    pending = await session.scalar(select(PendingSend).where(PendingSend.id == target_id))
    if pending is not None:
        staged = (await _pending_send_responses(session, [pending]))[0]
        staged.repeated = repeated
        return staged
    outbox = await session.scalar(
        select(Outbox).options(defer(Outbox.raw_source)).where(Outbox.id == target_id)
    )
    if outbox is None:
        raise HTTPException(
            status_code=409,
            detail="This message was taken back before it was sent, and is no longer held here. "
            "It goes out only as a new message, under a key of its own.",
        )
    files = await _files_of(session, OutboxAttachment.outbox_id, [outbox.id])
    answer = _to_response(outbox, files.get(outbox.id, []))
    answer.repeated = repeated
    return answer


@router.get("", response_model=list[OutboxResponse])
async def list_outbox(
    account_id: uuid.UUID | None = None,
    status: str | None = None,
    scope: Scope = Depends(current_scope),
) -> list[OutboxResponse]:
    """List outbox rows, newest first, optionally scoped to an account/status.

    A send still held in the undo-send staging table (not yet a real
    outbox row at all) is included, represented with status="pending" --
    the same value PostIMAP itself starts every accepted row at, so a
    caller filtering or displaying by status sees no difference between
    "queued by PostIMAP, not yet attempted" and "still inside its undo
    window". Requesting a status other than "pending" excludes staged
    rows, since neither describes them.
    """
    db = get_db_connection()
    account_ids = scope.narrow(account_id)
    async with db.session() as session:
        stmt = (
            select(Outbox)
            .options(defer(Outbox.raw_source))
            # One PostIMAP has emptied says only what became of it.
            .where(Outbox.account_id.in_(account_ids), Outbox.cleared_at.is_(None))
            .order_by(desc(Outbox.created_at))
        )
        if status is not None:
            stmt = stmt.where(Outbox.status == status)
        result = await session.execute(stmt)
        rows = list(result.scalars().all())

        files = await _files_of(session, OutboxAttachment.outbox_id, [o.id for o in rows])
        responses = [_to_response(o, files.get(o.id, [])) for o in rows]

        if status is None or status == "pending":
            staged = await list_pending_sends(session, account_ids)
            files = await _files_of(
                session, PendingSendAttachment.pending_send_id, [p.id for p in staged],
            )
            responses.extend(_pending_to_response(p, files.get(p.id, [])) for p in staged)

    responses.sort(key=lambda r: r.created_at, reverse=True)
    return responses


@router.get("/pending", response_model=list[PendingSendResponse])
async def list_outbox_pending(
    account_id: uuid.UUID | None = None, scope: Scope = Depends(current_scope),
) -> list[PendingSendResponse]:
    """List sends still inside their undo window, soonest first -- for the
    undo banner to rehydrate from on a fresh page load."""
    db = get_db_connection()
    async with db.session() as session:
        rows = await list_pending_sends(session, scope.narrow(account_id))
        return await _pending_send_responses(session, rows)


@router.get("/pending/{pending_send_id}/attachments/{attachment_id}")
async def get_pending_attachment(
    pending_send_id: uuid.UUID, attachment_id: uuid.UUID, scope: Scope = Depends(current_scope),
) -> Response:
    """One staged send's attachment content -- what Undo re-attaches to the
    composer it reopens. Answers for a cancelled send too, since that is
    when it is asked for; gone once the send has moved into outbox."""
    db = get_db_connection()
    async with db.session() as session:
        owner_account = await session.scalar(
            select(PendingSend.account_id).where(PendingSend.id == pending_send_id)
        )
        if owner_account is not None:
            scope.require_account(owner_account)
        row = (
            await session.execute(
                select(
                    PendingSendAttachment.meta, PendingSendAttachment.data,
                ).where(
                    PendingSendAttachment.id == attachment_id,
                    PendingSendAttachment.pending_send_id == pending_send_id,
                )
            )
        ).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="No such staged attachment")
    return _file_response(row.meta, row.data)


@router.post("/pending/{pending_send_id}/cancel", status_code=204)
async def cancel_outbox_pending(
    pending_send_id: uuid.UUID, scope: Scope = Depends(current_scope),
) -> None:
    """Cancel a send still inside its undo window.

    404 covers both "never existed" and "already sent or already
    cancelled" -- the client has no use for telling them apart, and by the
    time this call reaches the database either one is simply "too late".
    """
    db = get_db_connection()
    async with db.session() as session:
        account_id = await session.scalar(
            select(PendingSend.account_id).where(PendingSend.id == pending_send_id)
        )
        if account_id is not None:
            scope.require_account(account_id)
        cancelled = await cancel_pending_send(session, pending_send_id)
        # Undo settles a send stuck past its window, so its stalled alert
        # clears with the cancel rather than on the stalled pass's next tick.
        resolved = (
            await resolve_settled_stalled_alerts(session, pending_send_id) if cancelled else []
        )
    if not cancelled:
        raise HTTPException(
            status_code=404,
            detail=f"No cancellable pending send {pending_send_id}; it may already be sent.",
        )
    # See create_outbox's own stage_send push above -- the undo banner in
    # another connected tab needs to know this row is gone too.
    event_ring = get_event_ring()
    if event_ring is not None and account_id is not None:
        await event_ring.add(
            account_id, "outbox.updated", {"id": str(pending_send_id)},
        )
    if resolved:
        await announce_alerts_dismissed(db, event_ring, resolved)
    from mail_verdict.assistant.runner import mark_send_cancelled

    try:
        await mark_send_cancelled(db, pending_send_id)
    except Exception:
        # The mail is held back for good at this point. An error here would
        # tell the person that it is not.
        logger.exception("Could not note a cancelled send in its chat")


async def _given_up(session: AsyncSession, scope: Scope, outbox_id: uuid.UUID) -> Outbox:
    """The caller's message PostIMAP stopped trying to send or save.

    Raises:
        HTTPException: 404 for none of the caller's; 409 for one that was sent
            or is still tried, which a copy would make two of
    """
    account_id = await session.scalar(
        select(Outbox.account_id)
        .where(Outbox.id == outbox_id, Outbox.kind.in_(("send", "draft")))
    )
    if account_id is None:
        raise HTTPException(status_code=404, detail="No such message")
    scope.require_account(account_id)
    outbox = (
        await session.scalars(
            select(Outbox).options(defer(Outbox.raw_source)).where(Outbox.id == outbox_id)
        )
    ).one()
    if outbox.cleared_at is not None:
        raise HTTPException(status_code=404, detail="This message is no longer held here")
    if outbox.status != "dead":
        raise HTTPException(
            status_code=409,
            detail="This message was sent." if outbox.status == "sent"
            else "This message is still on its way out.",
        )
    return outbox


@router.get("/{outbox_id}", response_model=UnsentMessageResponse)
async def get_unsent_message(
    outbox_id: uuid.UUID, scope: Scope = Depends(current_scope),
) -> UnsentMessageResponse:
    """One message that could not be sent or saved, or whose sending is
    unclear (`may_have_been_sent`), as it was written."""
    db = get_db_connection()
    async with db.session() as session:
        outbox = await _given_up(session, scope, outbox_id)
        files = await session.execute(
            select(
                OutboxAttachment.id, OutboxAttachment.meta,
                content_size(OutboxAttachment.data).label("size_bytes"),
            ).where(OutboxAttachment.outbox_id == outbox_id)
        )
        return UnsentMessageResponse(
            id=outbox.id, account_id=outbox.account_id, kind=outbox.kind,
            may_have_been_sent=outbox.error_class == "unconfirmed",
            from_addr=outbox.from_addr, to=list(outbox.to_addrs or []),
            cc=list(outbox.cc_addrs) if outbox.cc_addrs else None,
            bcc=list(outbox.bcc_addrs) if outbox.bcc_addrs else None,
            subject=outbox.subject, body_text=outbox.body_text,
            body_html=_for_composing(outbox.body_html),
            in_reply_to=outbox.in_reply_to,
            references=list(outbox.msg_references) if outbox.msg_references else None,
            replaces_message_id=outbox.replaces_message_id,
            attachments=[
                PendingSendAttachmentSummary(
                    id=row.id, filename=row.meta["filename"],
                    content_type=row.meta["content_type"], size_bytes=row.size_bytes,
                    content_id=row.meta.get("content_id"),
                ) for row in files
            ],
        )


@router.get("/{outbox_id}/attachments/{attachment_id}")
async def get_unsent_attachment(
    outbox_id: uuid.UUID, attachment_id: uuid.UUID, scope: Scope = Depends(current_scope),
) -> Response:
    """The content of one file of such a message."""
    db = get_db_connection()
    async with db.session() as session:
        await _given_up(session, scope, outbox_id)
        row = (
            await session.execute(
                select(OutboxAttachment.meta, OutboxAttachment.data).where(
                    OutboxAttachment.id == attachment_id, OutboxAttachment.outbox_id == outbox_id,
                )
            )
        ).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="No such attachment")
    return _file_response(row.meta, row.data)


def _file_response(meta: dict[str, Any], data: bytes) -> Response:
    return Response(
        content=data, media_type=meta["content_type"] or "application/octet-stream",
        headers={"Content-Disposition": content_disposition(meta["filename"] or "attachment")},
    )


async def _files_of(
    session: AsyncSession, parent: InstrumentedAttribute[uuid.UUID], ids: Sequence[uuid.UUID],
) -> dict[uuid.UUID, list[OutboxAttachmentSummary]]:
    """The files of outgoing or staged messages by message, without opening
    what is in them. `parent` is the column naming the message."""
    if not ids:
        return {}
    model = parent.class_
    result = await session.execute(
        select(
            model.id, parent.label("parent"), model.meta,
            content_size(model.data).label("size_bytes"),
        ).where(parent.in_(ids))
    )
    files: dict[uuid.UUID, list[OutboxAttachmentSummary]] = {}
    for row in result:
        files.setdefault(row.parent, []).append(
            OutboxAttachmentSummary(
                id=row.id, filename=row.meta["filename"], content_type=row.meta["content_type"],
                size_bytes=row.size_bytes,
            )
        )
    return files


def _pending_to_response(
    pending: PendingSend, attachments: list[OutboxAttachmentSummary],
) -> OutboxResponse:
    """Represent a still-staged send as an OutboxResponse, so list_outbox()
    has one shape to return regardless of which table a row is currently
    in. There is no separate updated_at for a staged row -- nothing about
    it changes until it either becomes a real outbox row or is cancelled --
    so created_at stands in for both."""
    return OutboxResponse(
        id=pending.id,
        account_id=pending.account_id,
        kind="send",
        status="pending",
        from_addr=pending.from_addr,
        to=list(pending.to_addrs) if pending.to_addrs else [],
        cc=list(pending.cc_addrs) if pending.cc_addrs else None,
        bcc=list(pending.bcc_addrs) if pending.bcc_addrs else None,
        subject=pending.subject,
        error=None,
        attachments=attachments,
        created_at=pending.created_at,
        updated_at=pending.created_at,
    )


def _to_response(outbox: Outbox, attachments: list[OutboxAttachmentSummary]) -> OutboxResponse:
    """Build an OutboxResponse, mapping DB column names to the UI's wire names."""
    return OutboxResponse(
        id=outbox.id,
        account_id=outbox.account_id,
        kind=outbox.kind,
        status=outbox.status,
        from_addr=outbox.from_addr,
        to=list(outbox.to_addrs) if outbox.to_addrs else [],
        cc=list(outbox.cc_addrs) if outbox.cc_addrs else None,
        bcc=list(outbox.bcc_addrs) if outbox.bcc_addrs else None,
        subject=outbox.subject,
        error=outbox.error,
        error_class=outbox.error_class,
        headline=went_out_headline(None, outbox.error_class, None),
        attachments=attachments,
        created_at=outbox.created_at,
        updated_at=outbox.updated_at,
    )

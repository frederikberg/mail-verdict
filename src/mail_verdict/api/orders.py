"""
Orders API endpoints.

POST   /api/orders/list                              -- list, cursor paged (`before`), by kind
GET    /api/orders/{id}                              -- detail
PATCH  /api/orders/{id}                              -- favorite, open/closed, sealed, kind
DELETE /api/orders/{id}                              -- delete
POST   /api/orders/{id}/rewrite                      -- re-run the write call
POST   /api/orders/{id}/merge                        -- merge into another order
POST   /api/orders/{id}/mails/{mail_key}/detach       -- remove or move one mail
POST   /api/orders/catch-up                           -- sweep recent mail
POST   /api/orders/files                              -- add a file by hand
GET    /api/orders/files/{file_id}                    -- where an added file stands
GET    /api/orders/{id}/files/{file_id}               -- download an added file
DELETE /api/orders/{id}/files/{file_id}               -- delete an added file
GET    /api/orders/{id}/codes/{fact_id}.png           -- a code fact rendered as an image

Every route acts for the caller alone: an order, a file or a mail account that
belongs to someone else answers as if it did not exist (404; catch-up names an
account, so a foreign one is 403 as everywhere else).

An order is hidden from the list until it has been written once
(written_at is not null) -- see orders/repository.py's own write path.
`mail_key` in the detach route is order_mails.id, the row's own key, not
the durable msg_key text (see database/models.py's OrderMail docstring).
"""

from __future__ import annotations

import asyncio
import base64
import logging
import uuid
from collections.abc import Sequence
from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Query, Response, UploadFile
from sqlalchemy import Date, and_, cast, desc, func, or_, select

from mail_verdict.api.deps import current_scope
from mail_verdict.api.events import get_event_ring
from mail_verdict.api.outbox import _read_capped_attachment
from mail_verdict.api.schemas import (
    OrderCatchUpRequest,
    OrderCatchUpResponse,
    OrderCodeOut,
    OrderDetachRequest,
    OrderDetachResponse,
    OrderDetail,
    OrderDocumentOut,
    OrderFactOut,
    OrderFileStatus,
    OrderListItem,
    OrderListResponse,
    OrderMailOut,
    OrderMergeRequest,
    OrderUpdateRequest,
)
from mail_verdict.auth.scope import Scope
from mail_verdict.config import get_config
from mail_verdict.core.content_disposition import content_disposition
from mail_verdict.database.connection import get_db_connection
from mail_verdict.database.models import (
    Attachment,
    GlacierAttachment,
    Order,
    OrderDocument,
    OrderFact,
    OrderFile,
    OrderMail,
)
from mail_verdict.orders import files, matching, repository
from mail_verdict.orders.announce import announce
from mail_verdict.orders.carriers import tracking_url
from mail_verdict.orders.catch_up import run_catch_up
from mail_verdict.orders.locate import resolve_mails
from mail_verdict.orders.text import compose_title
from mail_verdict.settings import get_settings_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/orders", tags=["orders"])

_MAX_FILTER_LENGTH = 200

# Where an entry sits on the tickets timeline -- the one definition of the
# date rule, used to sort, to page and to answer. An entry with no event date
# sits on the UTC day of its first activity: the server knows no zone, so a
# client whose local day differs (an entry that arrived just after local
# midnight) shows it a day earlier than its own calendar would.
TIMELINE_DATE = func.coalesce(
    Order.event_start, cast(func.timezone("UTC", Order.first_activity_at), Date),
)


async def _account_ids_by_order(
    session: Any, order_ids: list[uuid.UUID],
) -> dict[uuid.UUID, list[uuid.UUID]]:
    if not order_ids:
        return {}
    result = await session.execute(
        select(OrderMail.order_id, OrderMail.account_id)
        .distinct()
        .where(OrderMail.order_id.in_(order_ids))
    )
    out: dict[uuid.UUID, list[uuid.UUID]] = {}
    for order_id, account_id in result.all():
        out.setdefault(order_id, [])
        if account_id not in out[order_id]:
            out[order_id].append(account_id)
    return out


async def _require_order(session: Any, user_id: uuid.UUID, *order_ids: uuid.UUID) -> None:
    """404 unless every given order is the user's -- a foreign one is
    indistinguishable from one that does not exist."""
    wanted = set(order_ids)
    result = await session.execute(
        select(Order.id).where(Order.id.in_(wanted), Order.user_id == user_id)
    )
    if len(result.scalars().all()) != len(wanted):
        raise HTTPException(status_code=404, detail="Order not found")


def _list_item(
    order: Order, account_ids: list[uuid.UUID], timeline_date: date | None,
) -> OrderListItem:
    return OrderListItem(
        id=order.id, merchant=order.merchant, subject=order.subject, status=order.status,
        title=compose_title(subject=order.subject, status=order.status), is_open=order.is_open,
        is_favorite=order.is_favorite, is_sealed=order.is_sealed,
        open_set_by=order.open_set_by,  # type: ignore[arg-type]
        expected_until=order.expected_until, icon=order.icon,
        summary_preview=order.summary_preview,
        kind=order.kind,  # type: ignore[arg-type]
        kind_set_by=order.kind_set_by,  # type: ignore[arg-type]
        event_start=order.event_start, event_end=order.event_end, timeline_date=timeline_date,
        first_mail_at=order.first_mail_at, last_mail_at=order.last_mail_at,
        first_activity_at=order.first_activity_at, last_activity_at=order.last_activity_at,
        mail_count=order.mail_count, file_count=order.file_count, account_ids=account_ids,
        text_stale=order.text_stale, updated_at=order.updated_at,
    )


def _matching_rows(rows: Sequence[Any], tokens: list[str], wanted: int) -> list[Any]:
    """The first `wanted` rows whose order holds every token."""
    out: list[Any] = []
    for row in rows:
        order = row.Order
        if matching.matches(
            tokens, (order.merchant, order.subject, order.status, order.summary),
        ):
            out.append(row)
            if len(out) == wanted:
                break
    return out


@router.post("/files", response_model=OrderFileStatus, status_code=202)
async def add_file(
    file: UploadFile = File(...),
    order_id: uuid.UUID | None = Form(default=None),
    scope: Scope = Depends(current_scope),
) -> OrderFileStatus:
    """
    Add a file of any type to the register; one that cannot be read (a
    Word file, an archive, a HEIC photo) is stored and listed as it came, and
    downloads under its own name. It is read and placed by the orders queue:
    into the entry `order_id` names, else into the entry the decide call
    picks or a new one (never refused as "not about an order" -- adding it
    was the person's decision). Answers at once with `pending`; poll
    `GET /orders/files/{file_id}`, or wait for the entry's `order.updated`.
    """
    user_id = scope.require_user()
    limits = get_config().order_files
    data = await _read_capped_attachment(file, limits.max_file_bytes)
    name = files.clean_filename(file.filename)
    file_type = files.detect_file_type(name, data[:4096])
    db = get_db_connection()
    async with db.session() as session:
        if order_id is not None:
            if not await files.order_exists(session, order_id, user_id=user_id):
                raise HTTPException(status_code=404, detail="Order not found")
            count, total = await files.entry_usage(session, order_id)
            if count + 1 > limits.max_files_per_order:
                raise HTTPException(
                    status_code=413,
                    detail=f"An entry holds at most {limits.max_files_per_order} files",
                )
            if total + len(data) > limits.max_total_bytes_per_order:
                raise HTTPException(
                    status_code=413, detail="The files of one entry exceed the total size limit",
                )
        state = await files.create_file(
            session, user_id=user_id, filename=name, content_type=files.FILE_TYPES[file_type],
            data=data, order_id=order_id,
        )
    return OrderFileStatus(
        file_id=state.file_id, order_id=state.order_id,
        status=state.status,  # type: ignore[arg-type]
        last_error=state.last_error,
    )


@router.get("/files/{file_id}", response_model=OrderFileStatus)
async def get_file_status(
    file_id: uuid.UUID, scope: Scope = Depends(current_scope),
) -> OrderFileStatus:
    db = get_db_connection()
    async with db.session() as session:
        state = await files.file_state(session, file_id, user_id=scope.require_user())
    if state is None:
        raise HTTPException(status_code=404, detail="File not found")
    return OrderFileStatus(
        file_id=state.file_id, order_id=state.order_id,
        status=state.status,  # type: ignore[arg-type]
        last_error=state.last_error,
    )


@router.post("/list", response_model=OrderListResponse)
async def list_orders(
    state: Annotated[str, Body(pattern="^(all|open)$")] = "all",
    before: Annotated[uuid.UUID | None, Body()] = None,
    limit: Annotated[int, Body(ge=1, le=500)] = 50,
    favorites: Annotated[bool, Body()] = False,
    q: Annotated[str | None, Body(max_length=_MAX_FILTER_LENGTH)] = None,
    kind: Annotated[str, Body(pattern="^(all|ticket|order|other)$")] = "all",
    sort: Annotated[str, Body(pattern="^(activity|event)$")] = "activity",
    scope: Scope = Depends(current_scope),
) -> OrderListResponse:
    """
    The caller's orders across every one of their accounts that has the
    feature on, newest first.

    `sort=activity` (default) orders by last activity (a mail or a file);
    `sort=event` by `timeline_date` -- the event date of a ticket, else the
    date of its first activity -- newest date first. `before` is the id of
    the last entry of the previous page and continues in the same sort.
    `kind` keeps one kind. `favorites` keeps only favorites, in any state.
    `q` keeps orders where every token of it (any order, typo-tolerant)
    matches the merchant, subject, status or summary -- the same tokenizer
    and per-token predicate as the mail search's fallback tier.
    """
    user_id = scope.require_user()
    db = get_db_connection()
    async with db.session() as session:
        sort_value = TIMELINE_DATE if sort == "event" else Order.last_activity_at
        cursor_value, cursor_id = None, None
        if before is not None:
            cursor_result = await session.execute(
                select(sort_value, Order.id).where(Order.id == before, Order.user_id == user_id)
            )
            cursor_row = cursor_result.one_or_none()
            if cursor_row is None:
                raise HTTPException(
                    status_code=400, detail=f"Invalid cursor: order {before} not found",
                )
            cursor_value, cursor_id = cursor_row

        stmt = select(Order, TIMELINE_DATE.label("timeline_date")).where(
            Order.user_id == user_id, Order.written_at.is_not(None),
        )
        if state == "open":
            stmt = stmt.where(Order.is_open.is_(True))
        if favorites:
            stmt = stmt.where(Order.is_favorite.is_(True))
        if kind != "all":
            stmt = stmt.where(Order.kind == kind)
        tokens = matching.tokens(q) if q else []
        if cursor_id is not None:
            # Rows without a sort value (never written, so never listed) sort last.
            after_cursor = (
                or_(
                    sort_value < cursor_value, sort_value.is_(None),
                    and_(sort_value == cursor_value, Order.id < cursor_id),
                )
                if cursor_value is not None
                else and_(sort_value.is_(None), Order.id < cursor_id)
            )
            stmt = stmt.where(after_cursor)
        stmt = stmt.order_by(desc(sort_value).nulls_last(), desc(Order.id))

        if tokens:
            # The texts are sealed, so the person's own rows are matched here.
            found = (await session.execute(stmt)).all()
            rows = await asyncio.to_thread(_matching_rows, found, tokens, limit + 1)
        else:
            rows = list((await session.execute(stmt.limit(limit + 1))).all())
        has_more = len(rows) > limit
        page = list(rows[:limit])
        account_ids = await _account_ids_by_order(session, [row.Order.id for row in page])

    items = [
        _list_item(row.Order, account_ids.get(row.Order.id, []), row.timeline_date)
        for row in page
    ]
    next_cursor = str(items[-1].id) if has_more and items else None
    return OrderListResponse(items=items, has_more=has_more, next_cursor=next_cursor)


async def _load_facts(session: Any, order_id: uuid.UUID) -> list[OrderFactOut]:
    result = await session.execute(
        select(
            OrderFact.id, OrderFact.kind, OrderFact.content,
            OrderFact.document_id, OrderFact.barcode_index,
        )
        .where(OrderFact.order_id == order_id)
        .order_by(OrderFact.position, OrderFact.created_at, OrderFact.id)
    )
    rows = result.all()

    # Barcodes of the documents that code facts point into -- the only
    # place the (sizeable) barcodes column is read.
    document_ids = {row.document_id for row in rows if row.document_id is not None}
    barcodes: dict[uuid.UUID, dict[int, dict[str, Any]]] = {}
    if document_ids:
        barcode_result = await session.execute(
            select(OrderDocument.id, OrderDocument.barcodes).where(
                OrderDocument.id.in_(document_ids)
            )
        )
        for document_id, entries in barcode_result.all():
            barcodes[document_id] = {
                entry["index"]: entry for entry in entries if "index" in entry
            }

    facts: list[OrderFactOut] = []
    for row in rows:
        code = None
        if row.kind == "code" and row.document_id is not None:
            entry = barcodes.get(row.document_id, {}).get(row.barcode_index)
            if entry is not None:
                payload = entry.get("text")
                code = OrderCodeOut(
                    format=str(entry.get("format", "")),
                    payload_text=payload if isinstance(payload, str) and payload.isprintable()
                    else None,
                    image_url=f"/api/orders/{order_id}/codes/{row.id}.png",
                    page=entry.get("page"),
                )
        value, carrier = row.content["value"], row.content.get("carrier")
        facts.append(
            OrderFactOut(
                id=row.id, kind=row.kind, label=row.content["label"], value=value,
                carrier=carrier,
                tracking_url=(
                    tracking_url(carrier, value) if row.kind == "tracking_number" else None
                ),
                code=code, document_id=row.document_id,
            )
        )
    return facts


async def _mail_attachment_urls(
    session: Any, documents: list[Any], message_by_mail: dict[tuple[uuid.UUID, bytes], uuid.UUID],
) -> dict[uuid.UUID, str]:
    """Download URLs of the mail documents, by document id: each mail
    document is matched to an attachment of where its mail is now -- the
    stored attachment id first, else the same filename and type (a resync
    or a move into the glacier gives a mail's attachments new ids)."""
    message_ids = set(message_by_mail.values())
    if not message_ids:
        return {}
    candidates: dict[uuid.UUID, list[Any]] = {}
    live = await session.execute(
        select(
            Attachment.id, Attachment.message_id, Attachment.filename, Attachment.content_type,
        ).where(Attachment.message_id.in_(message_ids))
    )
    for row in live.all():
        candidates.setdefault(row.message_id, []).append(row)
    glacier = await session.execute(
        select(
            GlacierAttachment.id, GlacierAttachment.glacier_message_id.label("message_id"),
            GlacierAttachment.filename, GlacierAttachment.content_type,
        ).where(GlacierAttachment.glacier_message_id.in_(message_ids))
    )
    for row in glacier.all():
        candidates.setdefault(row.message_id, []).append(row)

    urls: dict[uuid.UUID, str] = {}
    for document in documents:
        if document.source != "mail":
            continue
        message_id = message_by_mail.get((document.account_id, document.msg_key))
        attachments = candidates.get(message_id, []) if message_id is not None else []
        match = next((a for a in attachments if a.id == document.attachment_id), None) or next(
            (
                a for a in attachments
                if (a.filename or "") == document.filename
                and (a.content_type or "") == document.content_type
            ),
            None,
        )
        if match is not None:
            urls[document.id] = f"/api/messages/{message_id}/attachments/{match.id}"
    return urls


async def _load_documents(
    session: Any, order_id: uuid.UUID, mails: list[OrderMail], resolved: dict[uuid.UUID, Any],
) -> list[OrderDocumentOut]:
    # Never selects the text: a detail view does not show it.
    result = await session.execute(
        select(
            OrderDocument.id, OrderDocument.source, OrderDocument.account_id,
            OrderDocument.msg_key, OrderDocument.attachment_id, OrderDocument.file_id,
            OrderDocument.filename, OrderDocument.content_type, OrderDocument.size_bytes,
            OrderDocument.page_count, OrderDocument.method, OrderDocument.barcodes,
            OrderDocument.text_chars_total,
            func.coalesce(
                OrderMail.received_at, OrderFile.created_at, OrderDocument.extracted_at,
            ).label("received_at"),
        )
        .outerjoin(
            OrderMail,
            and_(
                OrderDocument.source == "mail",
                OrderMail.account_id == OrderDocument.account_id,
                OrderMail.msg_key == OrderDocument.msg_key,
            ),
        )
        .outerjoin(OrderFile, OrderFile.id == OrderDocument.file_id)
        .where(OrderDocument.order_id == order_id)
    )
    # A mail's logo or tracking pixel that held nothing readable is not a document.
    rows = [
        row for row in result.all()
        if row.source == "file" or not row.content_type.startswith("image/")
        or row.text_chars_total > 0 or row.barcodes
    ]
    # Newest first, then by name, which only this side can read.
    rows.sort(key=lambda row: (row.filename, row.id))
    rows.sort(key=lambda row: row.received_at, reverse=True)

    message_by_mail = {
        (m.account_id, m.msg_key): resolved[m.id].message_id
        for m in mails if resolved[m.id].message_id is not None
    }
    mail_urls = await _mail_attachment_urls(session, rows, message_by_mail)

    documents: list[OrderDocumentOut] = []
    for row in rows:
        if row.source == "file":
            download_url: str | None = f"/api/orders/{order_id}/files/{row.file_id}"
            message_id = None
        else:
            download_url = mail_urls.get(row.id)
            message_id = message_by_mail.get((row.account_id, row.msg_key))
        documents.append(
            OrderDocumentOut(
                id=row.id, source=row.source, message_id=message_id,
                attachment_id=row.attachment_id, file_id=row.file_id, filename=row.filename,
                content_type=row.content_type, size_bytes=row.size_bytes,
                received_at=row.received_at, page_count=row.page_count, method=row.method,
                barcode_count=len(row.barcodes or []), download_url=download_url,
            )
        )
    return documents


async def _load_detail(session: Any, user_id: uuid.UUID, order_id: uuid.UUID) -> OrderDetail | None:
    order_result = await session.execute(
        select(Order, TIMELINE_DATE.label("timeline_date")).where(
            Order.id == order_id, Order.user_id == user_id,
        )
    )
    order_row = order_result.one_or_none()
    if order_row is None:
        return None
    order = order_row.Order

    account_ids = (await _account_ids_by_order(session, [order_id])).get(order_id, [])
    facts = await _load_facts(session, order_id)

    mails_result = await session.execute(
        select(OrderMail).where(OrderMail.order_id == order_id).order_by(OrderMail.received_at)
    )
    mails = list(mails_result.scalars().all())
    resolved = await resolve_mails(session, mails)
    documents = await _load_documents(session, order_id, mails, resolved)

    mail_items = [
        OrderMailOut(
            key=m.id, account_id=m.account_id,
            message_id=resolved[m.id].message_id, thread_id=m.thread_id,
            location=resolved[m.id].location, folder_id=resolved[m.id].folder_id,
            is_seen=resolved[m.id].is_seen, subject=m.subject, from_addr=m.from_addr,
            received_at=m.received_at, attached_by=m.attached_by,
        )
        for m in mails
    ]

    base = _list_item(order, account_ids, order_row.timeline_date)
    return OrderDetail(
        **base.model_dump(), summary=order.summary or "", facts=facts,
        mails=mail_items, documents=documents,
    )


@router.get("/{order_id}", response_model=OrderDetail)
async def get_order(order_id: uuid.UUID, scope: Scope = Depends(current_scope)) -> OrderDetail:
    db = get_db_connection()
    async with db.session() as session:
        detail = await _load_detail(session, scope.require_user(), order_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="Order not found")
    return detail


@router.get("/{order_id}/files/{file_id}")
async def download_file(
    order_id: uuid.UUID, file_id: uuid.UUID, scope: Scope = Depends(current_scope),
) -> Response:
    """Stream a file added to the register, with its content type and a
    download disposition."""
    db = get_db_connection()
    async with db.session() as session:
        result = await session.execute(
            select(OrderFile.filename, OrderFile.content_type, OrderFile.data)
            .join(Order, Order.id == OrderFile.order_id)
            .where(
                OrderFile.id == file_id, OrderFile.order_id == order_id,
                Order.user_id == scope.require_user(),
            )
        )
        row = result.first()
    if row is None:
        raise HTTPException(status_code=404, detail="File not found")
    return Response(
        content=row.data, media_type=row.content_type or "application/octet-stream",
        headers={"Content-Disposition": content_disposition(row.filename)},
    )


@router.delete("/{order_id}/files/{file_id}", status_code=204)
async def delete_file(
    order_id: uuid.UUID, file_id: uuid.UUID, scope: Scope = Depends(current_scope),
) -> None:
    """Delete a file of an entry, with its document and codes. The entry is
    deleted when nothing else is left of it, otherwise rewritten. Mail
    attachments are never touched."""
    user_id = scope.require_user()
    db = get_db_connection()
    async with db.session() as session:
        try:
            await _require_order(session, user_id, order_id)
        except HTTPException:
            raise HTTPException(status_code=404, detail="File not found") from None
        order_deleted = await files.delete_file(session, order_id, file_id)
    if order_deleted is None:
        raise HTTPException(status_code=404, detail="File not found")
    await _announce(user_id, order_id, "deleted" if order_deleted else "updated")


@router.get("/{order_id}/codes/{fact_id}.png")
async def get_code_image(
    order_id: uuid.UUID, fact_id: uuid.UUID, scale: int = Query(default=8, ge=1, le=16),
    scope: Scope = Depends(current_scope),
) -> Response:
    """A code fact as a PNG a gate scanner reads: the stored payload encoded
    again at `scale` pixels per module, else the crop of the code taken from
    the document when the format has no writer."""
    db = get_db_connection()
    async with db.session() as session:
        result = await session.execute(
            select(OrderFact.document_id, OrderFact.barcode_index)
            .join(Order, Order.id == OrderFact.order_id)
            .where(
                OrderFact.id == fact_id, OrderFact.order_id == order_id, OrderFact.kind == "code",
                Order.user_id == scope.require_user(),
            )
        )
        fact = result.first()
        entry = None
        if fact is not None and fact.document_id is not None:
            barcodes = (
                await session.execute(
                    select(OrderDocument.barcodes).where(OrderDocument.id == fact.document_id)
                )
            ).scalar_one_or_none() or []
            entry = next((b for b in barcodes if b.get("index") == fact.barcode_index), None)
    if entry is None:
        raise HTTPException(status_code=404, detail="Code not found")

    from mail_verdict.orders.extract.barcodes import render_code

    shown = entry.get("text")
    image = await asyncio.to_thread(
        render_code, base64.b64decode(entry.get("bytes_b64") or ""),
        str(entry.get("format", "")), shown if isinstance(shown, str) else None, scale,
    )
    if image is None and entry.get("crop_b64"):
        image = base64.b64decode(entry["crop_b64"])
    if image is None:
        raise HTTPException(status_code=404, detail="Code cannot be drawn")
    return Response(
        content=image, media_type="image/png",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@router.patch("/{order_id}", response_model=OrderDetail)
async def update_order(
    order_id: uuid.UUID, request: OrderUpdateRequest, scope: Scope = Depends(current_scope),
) -> OrderDetail:
    """Favorite, open/closed, sealed and kind. A person's open/closed
    decision sticks until the next mail arrives; a person's kind sticks for
    good (see orders/repository.py)."""
    user_id = scope.require_user()
    db = get_db_connection()
    async with db.session() as session:
        await _require_order(session, user_id, order_id)
        updated = await repository.update_controls(
            session, order_id, is_favorite=request.is_favorite, is_open=request.is_open,
            is_sealed=request.is_sealed, kind=request.kind,
        )
        if not updated:
            raise HTTPException(status_code=404, detail="Order not found")
        detail = await _load_detail(session, user_id, order_id)
    assert detail is not None
    await _announce(user_id, order_id, "updated")
    return detail


@router.delete("/{order_id}", status_code=204)
async def delete_order(order_id: uuid.UUID, scope: Scope = Depends(current_scope)) -> None:
    """Delete an order. No mail is touched."""
    user_id = scope.require_user()
    db = get_db_connection()
    async with db.session() as session:
        await _require_order(session, user_id, order_id)
        deleted = await repository.delete_order(session, order_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Order not found")
    await _announce(user_id, order_id, "deleted")


@router.post("/{order_id}/rewrite", status_code=202)
async def rewrite_order(order_id: uuid.UUID, scope: Scope = Depends(current_scope)) -> None:
    """Enqueue a manual rewrite of an order's title and summary."""
    db = get_db_connection()
    async with db.session() as session:
        await _require_order(session, scope.require_user(), order_id)
        await repository.enqueue_write_job(session, order_id, priority=10, origin="manual")


@router.post("/{order_id}/merge", response_model=OrderDetail)
async def merge_order(
    order_id: uuid.UUID, request: OrderMergeRequest, scope: Scope = Depends(current_scope),
) -> OrderDetail:
    """Merge `order_id` into `request.into`. The source disappears."""
    if order_id == request.into:
        raise HTTPException(status_code=400, detail="Cannot merge an order into itself")
    user_id = scope.require_user()
    db = get_db_connection()
    async with db.session() as session:
        await _require_order(session, user_id, order_id, request.into)
        await repository.merge_order(session, source_id=order_id, target_id=request.into)
        await repository.mark_text_stale(session, request.into)
        await repository.enqueue_write_job(session, request.into, priority=10, origin="manual")
        detail = await _load_detail(session, user_id, request.into)
    assert detail is not None
    await _announce(user_id, order_id, "deleted")
    await _announce(user_id, request.into, "updated")
    return detail


@router.post("/{order_id}/mails/{mail_key}/detach", response_model=OrderDetachResponse)
async def detach_mail(
    order_id: uuid.UUID, mail_key: uuid.UUID, request: OrderDetachRequest,
    scope: Scope = Depends(current_scope),
) -> OrderDetachResponse:
    """Remove a mail from its order, optionally moving it to another --
    never bundled automatically again either way (uq_order_mails_account
    _msg_key holds; the job row for it is left as-is so a catch-up never
    reconsiders it). Answers the order it left, or a null order when
    that was its last mail and the order is gone."""
    user_id = scope.require_user()
    db = get_db_connection()
    async with db.session() as session:
        await _require_order(session, user_id, order_id)
        mail_result = await session.execute(
            select(OrderMail).where(OrderMail.id == mail_key, OrderMail.order_id == order_id)
        )
        mail = mail_result.scalar_one_or_none()
        if mail is None:
            raise HTTPException(status_code=404, detail="Mail not found in this order")

        if request.move_to is not None:
            await _require_order(session, user_id, request.move_to)

        removed_order_id = await repository.detach_mail(
            session, mail_key, move_documents_to=request.move_to,
        )
        assert removed_order_id == order_id

        if request.move_to is not None:
            await repository.attach_mail(
                session, order_id=request.move_to, account_id=mail.account_id,
                msg_key=mail.msg_key, message_id=mail.message_id, thread_id=mail.thread_id,
                subject=mail.subject, from_addr=mail.from_addr, received_at=mail.received_at,
                attached_by="user",
            )
            await repository.recompute_aggregates(session, request.move_to)
            await repository.mark_text_stale(session, request.move_to)
            await repository.enqueue_write_job(
                session, request.move_to, priority=10, origin="manual",
            )

        remaining = await repository.recompute_aggregates(session, order_id)
        order_deleted = False
        if remaining == 0:
            order_deleted = await repository.delete_order_if_empty(session, order_id)
        else:
            await repository.mark_text_stale(session, order_id)
            await repository.enqueue_write_job(session, order_id, priority=10, origin="manual")

        detail = None if order_deleted else await _load_detail(session, user_id, order_id)

    if request.move_to is not None:
        await _announce(user_id, request.move_to, "updated")
    await _announce(user_id, order_id, "deleted" if order_deleted else "updated")
    return OrderDetachResponse(order=detail)


@router.post("/catch-up", response_model=OrderCatchUpResponse)
async def catch_up(
    request: OrderCatchUpRequest, scope: Scope = Depends(current_scope),
) -> OrderCatchUpResponse:
    """Sweep recent mail of one of the caller's accounts, under their own
    filter patterns."""
    scope.require_account(request.account_id)
    db = get_db_connection()
    result = await run_catch_up(
        db, get_settings_service(), user_id=scope.require_user(), account_id=request.account_id,
        days=request.days, dry_run=request.dry_run,
    )
    return OrderCatchUpResponse(
        considered=result.considered, passed=result.passed, queued=result.queued,
    )


async def _announce(user_id: uuid.UUID, order_id: uuid.UUID, change: str) -> None:
    await announce(get_event_ring(), user_id, order_id, change)

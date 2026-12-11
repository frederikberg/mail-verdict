"""
Orders and tickets: the register that bundles every mail and file about one
purchase, booking or ticket. Reading gives facts, codes and PINs in full;
changing covers the entry's own flags, a rewrite of its summary, and
deletion (which always asks and never touches mail).
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from mail_verdict.api.assistant_schemas import FieldChange
from mail_verdict.api.orders import (
    delete_file,
    delete_order,
    get_order,
    list_orders,
    rewrite_order,
    update_order,
)
from mail_verdict.api.schemas import OrderDetail, OrderUpdateRequest
from mail_verdict.assistant.tools.base import (
    Plan,
    PlannedChange,
    ReceiptDraft,
    ToolContext,
    ToolResult,
    ToolSpec,
)
from mail_verdict.assistant.tools.common import (
    Guard,
    ToolRefusal,
    as_json,
    clip,
    failure,
    order_chip,
    parse_id,
    quoted,
    refusing,
)

Kind = Literal["ticket", "order", "other"]


def _guarded(fn: Any) -> Any:
    async def run(ctx: ToolContext, args: Any, guard: Guard) -> ToolResult:
        try:
            return await fn(ctx, args)  # type: ignore[no-any-return]
        except ToolRefusal as exc:
            return failure(str(exc))

    return run


async def _order(ctx: ToolContext, order_id: str) -> OrderDetail:
    with refusing():
        return await get_order(parse_id(order_id, "order_id"), ctx.scope)


class ListOrdersArgs(BaseModel):
    query: str | None = Field(
        default=None, description="Words from the merchant, subject, status or summary",
    )
    kind: Literal["all", "ticket", "order", "other"] = "all"
    state: Literal["all", "open"] = Field(
        default="all", description="open: still expecting something",
    )
    favorites: bool = False
    sort: Literal["activity", "event"] = Field(
        default="activity",
        description="event: by the date of the event, to find a stay or a concert by its day",
    )
    limit: int = Field(default=20, ge=1, le=50)


async def _list_orders(ctx: ToolContext, args: ListOrdersArgs) -> ToolResult:
    with refusing():
        page = await list_orders(
            state=args.state, before=None, limit=args.limit, favorites=args.favorites,
            q=args.query, kind=args.kind, sort=args.sort, scope=ctx.scope,
        )
    rows = [
        {
            "order_id": str(o.id), "title": o.title, "merchant": o.merchant, "kind": o.kind,
            "status": o.status, "open": o.is_open, "favorite": o.is_favorite,
            "sealed": o.is_sealed, "event_start": o.event_start, "event_end": o.event_end,
            "last_activity_at": o.last_activity_at, "mails": o.mail_count, "files": o.file_count,
            "summary_preview": o.summary_preview,
        }
        for o in page.items
    ]
    return ToolResult(
        content=as_json({"orders": rows, "more": page.has_more}),
        sentence="Looked through your orders and tickets"
        + (f" for {args.query}" if args.query else ""),
        chips=[order_chip(o) for o in page.items[:10]],
    )


class OrderIdArgs(BaseModel):
    order_id: str


async def _get_order(ctx: ToolContext, args: OrderIdArgs) -> ToolResult:
    order = await _order(ctx, args.order_id)
    return ToolResult(
        content=clip(as_json(order.model_dump(mode="json")), 60000),
        sentence=f"Looked at {quoted(order.title)}", chips=[order_chip(order)],
    )


class UpdateOrderArgs(BaseModel):
    order_id: str
    favorite: bool | None = None
    open: bool | None = Field(default=None, description="false closes it: nothing more expected")
    sealed: bool | None = Field(default=None, description="true stops new mail from joining it")
    kind: Kind | None = None


async def _plan_update(ctx: ToolContext, args: UpdateOrderArgs) -> Plan:
    order = await _order(ctx, args.order_id)
    changes = []
    for label, before, after in (
        ("Favourite", order.is_favorite, args.favorite),
        ("Open", order.is_open, args.open),
        ("Sealed", order.is_sealed, args.sealed),
        ("Kind", order.kind, args.kind),
    ):
        if after is not None and after != before:
            changes.append(FieldChange(label=label, before=str(before), after=str(after)))
    if not changes:
        raise ToolRefusal("Nothing would change.")
    return Plan(
        kind="order.update",
        changes=[PlannedChange(
            sentence=f"Change {quoted(order.title)}", chips=[order_chip(order)], changes=changes,
        )],
    )


def _update_request(args: UpdateOrderArgs) -> OrderUpdateRequest:
    fields: dict[str, Any] = {
        key: value for key, value in (
            ("is_favorite", args.favorite), ("is_open", args.open),
            ("is_sealed", args.sealed), ("kind", args.kind),
        ) if value is not None
    }
    return OrderUpdateRequest(**fields)


async def _run_update(ctx: ToolContext, args: UpdateOrderArgs, guard: Guard) -> ToolResult:
    try:
        order = await _order(ctx, args.order_id)
        with refusing():
            updated = await update_order(
                order.id,
                _update_request(args),
                ctx.scope,
            )
    except ToolRefusal as exc:
        return ToolResult(content=str(exc), is_error=True, receipts=[ReceiptDraft(
            "Could not change the order", "order", status="failed", error=str(exc),
        )])
    return ToolResult(
        content=as_json({"order_id": str(updated.id), "favorite": updated.is_favorite,
                         "open": updated.is_open, "sealed": updated.is_sealed,
                         "kind": updated.kind}),
        receipts=[ReceiptDraft(
            f"Changed {quoted(updated.title)}", "order", [order_chip(updated)],
        )],
    )


async def _plan_rewrite(ctx: ToolContext, args: OrderIdArgs) -> Plan:
    order = await _order(ctx, args.order_id)
    return Plan(
        kind="order.update",
        changes=[PlannedChange(
            sentence=f"Rewrite the title and summary of {quoted(order.title)} from its mails "
            "and files",
            chips=[order_chip(order)],
        )],
    )


async def _run_rewrite(ctx: ToolContext, args: OrderIdArgs, guard: Guard) -> ToolResult:
    try:
        order = await _order(ctx, args.order_id)
        with refusing():
            await rewrite_order(order.id, ctx.scope)
    except ToolRefusal as exc:
        return ToolResult(content=str(exc), is_error=True, receipts=[ReceiptDraft(
            "Could not ask for a rewrite", "order", status="failed", error=str(exc),
        )])
    return ToolResult(
        content=as_json({"queued": True, "note": "The new text appears shortly."}),
        receipts=[ReceiptDraft(
            f"Asked for a new title and summary of {quoted(order.title)}", "order",
            [order_chip(order)],
        )],
    )


class DeleteOrderArgs(BaseModel):
    order_id: str
    file_id: str | None = Field(
        default=None, description="Delete only this uploaded file of the order, not the order",
    )


async def _plan_delete(ctx: ToolContext, args: DeleteOrderArgs) -> Plan:
    order = await _order(ctx, args.order_id)
    if args.file_id:
        parse_id(args.file_id, "file_id")
        file_name = next(
            (d.filename for d in order.documents if str(getattr(d, "file_id", "")) == args.file_id),
            None,
        )
        sentence = (
            f"Delete the file {file_name or 'chosen'} of {quoted(order.title)} "
            "(the order is deleted too when nothing else is left of it)"
        )
    else:
        sentence = f"Delete the order {quoted(order.title)} (no mail is touched)"
    return Plan(
        kind="order.delete",
        changes=[PlannedChange(sentence=sentence, chips=[order_chip(order)])],
    )


async def _run_delete(ctx: ToolContext, args: DeleteOrderArgs, guard: Guard) -> ToolResult:
    try:
        order = await _order(ctx, args.order_id)
        with refusing():
            if args.file_id:
                await delete_file(order.id, parse_id(args.file_id, "file_id"), ctx.scope)
            else:
                await delete_order(order.id, ctx.scope)
    except ToolRefusal as exc:
        return ToolResult(content=str(exc), is_error=True, receipts=[ReceiptDraft(
            "Could not delete it", "delete", status="failed", error=str(exc),
        )])
    text = (
        f"Deleted a file of {quoted(order.title)}" if args.file_id
        else f"Deleted the order {quoted(order.title)}"
    )
    return ToolResult(content=as_json({"deleted": True}), receipts=[ReceiptDraft(text, "delete")])


TOOLS: list[ToolSpec] = [
    ToolSpec(
        "list_orders",
        "Find orders, tickets and bookings by words, kind or the date of the event.",
        ListOrdersArgs, _guarded(_list_orders),
        starting=lambda a: "Looking through your orders and tickets",
    ),
    ToolSpec(
        "get_order",
        "One order or ticket in full: summary, facts (numbers, dates, places, codes and PINs, "
        "which may be given in full), its mails and files.", OrderIdArgs, _guarded(_get_order),
        starting=lambda a: "Looking at an order",
    ),
    ToolSpec(
        "update_order", "Mark an order a favourite, close or seal it, or change its kind.",
        UpdateOrderArgs, _run_update, plan=_plan_update,
    ),
    ToolSpec(
        "rewrite_order",
        "Have the order's title and summary written again from its mails and files; only when "
        "the text is stale or wrong. The text cannot be written by hand.",
        OrderIdArgs, _run_rewrite, plan=_plan_rewrite,
    ),
    ToolSpec(
        "delete_order",
        "Delete an order, or one uploaded file of it. Only when asked for exactly that.",
        DeleteOrderArgs, _run_delete, plan=_plan_delete,
    ),
]

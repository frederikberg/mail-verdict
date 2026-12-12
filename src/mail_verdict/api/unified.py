"""
Unified view API endpoints.

A unified view merges any set of folders, across accounts, into one mail
list. Views live in unified_views; which folders each one shows lives in
unified_view_folders, and one folder may belong to several views.

PUT /api/accounts/:id/emoji — set account emoji (via AccountPrefs)
GET /api/unified/folders — every view with its member folders and counts
POST /api/unified/views — create a view
PATCH /api/unified/views/:id — rename a view, or set or clear its emoji
DELETE /api/unified/views/:id — delete a view (its folders and mail are untouched)
GET /api/unified/mails — one view's messages, paged, threaded and filtered
  exactly as an account's own list is
GET /api/unified/folder-order — view display order, by name
PUT /api/unified/folder-order — save view display order

A folder's own memberships are set via PATCH /folders/{folder_id}/prefs
(folder_management.py) -- one write surface for every folder preference.

A view belongs to the user who created it (unified_views.user_id) and shows
only folders of that user's own accounts: another user's view is a 403 by id
and invisible by name or in a list, and a view never reaches a folder of an
account its owner does not own.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Collection, Sequence
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import case, delete, insert, or_, select, text
from sqlalchemy import func as sa_func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.api.access import owned_account
from mail_verdict.api.deps import current_scope, get_account_prefs_repo
from mail_verdict.api.events import get_event_ring
from mail_verdict.api.mails import list_message_page
from mail_verdict.api.schemas import (
    EmojiUpdate,
    MessageListResponse,
    UnifiedFolderOrderResponse,
    UnifiedFolderOrderUpdate,
    UnifiedFolderResponse,
    UnifiedFolderSource,
    UnifiedViewCreate,
    UnifiedViewResponse,
    UnifiedViewUpdate,
)
from mail_verdict.auth.ownership import account_display_name, owner_of_account
from mail_verdict.auth.scope import Scope
from mail_verdict.core.folder_roles import effective_role_of
from mail_verdict.database.connection import get_db_connection
from mail_verdict.database.models import (
    Account,
    AccountOwner,
    AccountPrefs,
    Folder,
    FolderPrefs,
    GlacierMessage,
    Message,
    UnifiedView,
    UnifiedViewFolder,
)

logger = logging.getLogger(__name__)

# Account-scoped endpoint for emoji
account_router = APIRouter(
    prefix="/accounts/{account_id}", tags=["unified-view"], dependencies=[Depends(owned_account)],
)

# Top-level unified endpoints
unified_router = APIRouter(prefix="/unified", tags=["unified-view"])


# --- Account-scoped configuration ---


@account_router.put("/emoji")
async def set_account_emoji(
    account_id: uuid.UUID,
    request: EmojiUpdate,
) -> dict[str, str | None]:
    """Set the emoji icon for an account (stored in AccountPrefs)."""
    db = get_db_connection()
    async with db.session() as session:
        result = await session.execute(
            select(Account).where(Account.id == account_id)
        )
        if result.scalar_one_or_none() is None:
            raise HTTPException(status_code=404, detail="Account not found")

    prefs_repo = get_account_prefs_repo()
    await prefs_repo.update(account_id, emoji=request.emoji)

    # AccountPrefs is MailVerdict's own table -- see api/accounts.py's
    # update_account() for the same reasoning on its own emoji/spam_enabled
    # patch path.
    event_ring = get_event_ring()
    if event_ring is not None:
        await event_ring.add(account_id, "account.changed", {"id": str(account_id), "op": "update"})

    return {"emoji": request.emoji}


# --- Membership, shared with folder_management.py and accounts.py ---


def member_folder_ids(view_id: uuid.UUID, account_ids: Collection[uuid.UUID]) -> Any:
    """The folders a view actually shows: its members on an active account
    of `account_ids` that have not been deleted, unioned with any member
    that names a still-enabled glacier folder -- a glacier id never appears
    in Folder at all (it is synthetic, D2), so the plain join above would
    silently drop it (design section 4.5).

    `account_ids` is the viewer's own accounts: a membership naming a
    folder of any other account (one reassigned to another owner) shows
    nothing."""
    real = (
        select(UnifiedViewFolder.folder_id)
        .join(Folder, Folder.id == UnifiedViewFolder.folder_id)
        .join(Account, Account.id == Folder.account_id)
        .where(
            UnifiedViewFolder.view_id == view_id,
            Folder.deleted_at.is_(None),
            Account.is_active.is_(True),
            Account.id.in_(account_ids),
        )
    )
    glacier = (
        select(UnifiedViewFolder.folder_id)
        .join(AccountPrefs, AccountPrefs.glacier_folder_id == UnifiedViewFolder.folder_id)
        .join(Account, Account.id == AccountPrefs.account_id)
        .where(
            UnifiedViewFolder.view_id == view_id,
            AccountPrefs.glacier_enabled.is_(True),
            Account.is_active.is_(True),
            Account.id.in_(account_ids),
        )
    )
    return real.union(glacier)


async def view_ids_by_folder(
    session: AsyncSession, folder_ids: Sequence[uuid.UUID],
) -> dict[uuid.UUID, list[uuid.UUID]]:
    """Every view each of these folders belongs to, in sidebar order -- only
    views of the user who owns the folder's account."""
    if not folder_ids:
        return {}
    folder_account = (
        select(Folder.id.label("folder_id"), Folder.account_id.label("account_id"))
        .union(
            select(
                AccountPrefs.glacier_folder_id.label("folder_id"),
                AccountPrefs.account_id.label("account_id"),
            ).where(AccountPrefs.glacier_folder_id.is_not(None))
        )
        .subquery()
    )
    result = await session.execute(
        select(UnifiedViewFolder.folder_id, UnifiedViewFolder.view_id)
        .join(UnifiedView, UnifiedView.id == UnifiedViewFolder.view_id)
        .join(folder_account, folder_account.c.folder_id == UnifiedViewFolder.folder_id)
        .join(AccountOwner, AccountOwner.account_id == folder_account.c.account_id)
        .where(
            UnifiedViewFolder.folder_id.in_(folder_ids),
            UnifiedView.user_id == AccountOwner.user_id,
        )
        .order_by(UnifiedView.position, UnifiedView.name)
    )
    by_folder: dict[uuid.UUID, list[uuid.UUID]] = {}
    for folder_id, view_id in result.all():
        by_folder.setdefault(folder_id, []).append(view_id)
    return by_folder


async def set_folder_views(
    session: AsyncSession, folder_id: uuid.UUID, view_ids: Sequence[uuid.UUID],
) -> None:
    """Make view_ids the complete set of views this folder belongs to.

    404 for a folder that does not exist (or was deleted) or a view id
    that names no view, 403 for a view that is not the folder's owner's --
    checked before anything is written, so a bad request changes nothing.
    A view holds only its own user's folders, so the user is the owner of
    the folder's account; the route has already checked the caller is it."""
    # The multi-select saves on every tick, so two writes for one folder can
    # overlap. Held until this transaction commits, the lock has each one
    # replace the whole set in turn; otherwise the later insert collides
    # with rows the earlier one committed after this delete had already run.
    await session.execute(
        text(
            "SELECT pg_advisory_xact_lock(hashtext('unified_view_folders'), hashtext(:folder))"
        ),
        {"folder": str(folder_id)},
    )
    folder_account_id = await session.scalar(
        select(Folder.account_id).where(Folder.id == folder_id, Folder.deleted_at.is_(None))
    )
    if folder_account_id is None:
        # A glacier folder id is synthetic -- never a Folder row (D2) --
        # so it is checked against account_prefs instead.
        folder_account_id = await session.scalar(
            select(AccountPrefs.account_id).where(
                AccountPrefs.glacier_folder_id == folder_id,
                AccountPrefs.glacier_enabled.is_(True),
            )
        )
        if folder_account_id is None:
            raise HTTPException(status_code=404, detail="Folder not found")
    owner_id = await owner_of_account(session, folder_account_id)

    wanted = list(dict.fromkeys(view_ids))
    if wanted:
        rows = await session.execute(
            select(UnifiedView.id, UnifiedView.user_id).where(UnifiedView.id.in_(wanted))
        )
        found = {view_id: user_id for view_id, user_id in rows.all()}
        missing = [v for v in wanted if v not in found]
        if missing:
            raise HTTPException(status_code=404, detail=f"Unified view {missing[0]} not found")
        if owner_id is None or any(found[v] != owner_id for v in wanted):
            raise HTTPException(status_code=403, detail="forbidden")

    await session.execute(
        delete(UnifiedViewFolder).where(UnifiedViewFolder.folder_id == folder_id)
    )
    if wanted:
        await session.execute(
            insert(UnifiedViewFolder),
            [{"view_id": v, "folder_id": folder_id} for v in wanted],
        )


async def drop_account_memberships(session: AsyncSession, account_id: uuid.UUID) -> None:
    """Take every folder of an account out of every view -- for an account
    that has just changed owner, whose folders belong in none of the previous
    owner's views. The caller commits."""
    folders = select(Folder.id).where(Folder.account_id == account_id)
    glacier = select(AccountPrefs.glacier_folder_id).where(
        AccountPrefs.account_id == account_id, AccountPrefs.glacier_folder_id.is_not(None),
    )
    await session.execute(
        delete(UnifiedViewFolder).where(
            or_(UnifiedViewFolder.folder_id.in_(folders), UnifiedViewFolder.folder_id.in_(glacier))
        )
    )


async def announce_views_changed(user_id: uuid.UUID) -> None:
    """Views belong to a user and no single account, so the event goes on
    the user's own ring key and reaches only that user's open clients.
    folder.changed, since the client already refreshes every folder-related
    cache, the unified ones included, on it."""
    event_ring = get_event_ring()
    if event_ring is not None:
        await event_ring.add(user_id, "folder.changed", {})


async def _owned_view(session: AsyncSession, scope: Scope, view_id: uuid.UUID) -> UnifiedView:
    """The view, 404 if nothing has that id and 403 if it is not the
    caller's -- a view with no owner is nobody's."""
    view = await session.get(UnifiedView, view_id)
    if view is None:
        raise HTTPException(status_code=404, detail="Unified view not found")
    if scope.user_id is None or view.user_id != scope.user_id:
        raise HTTPException(status_code=403, detail="forbidden")
    return view


# --- Views ---


@unified_router.get("/folders", response_model=list[UnifiedFolderResponse])
async def list_unified_folders(
    scope: Scope = Depends(current_scope),
) -> list[UnifiedFolderResponse]:
    """
    The caller's unified views, in sidebar order, with their member folders
    (of the caller's own accounts) and their summed counts. A folder
    belonging to two views counts in both.
    """
    user_id = scope.require_user()
    db = get_db_connection()
    async with db.session() as session:
        views = list(
            (await session.execute(
                select(UnifiedView)
                .where(UnifiedView.user_id == user_id)
                .order_by(UnifiedView.position, UnifiedView.name)
            )).scalars().all()
        )
        stmt = (
            select(
                UnifiedViewFolder.view_id,
                Folder,
                FolderPrefs.special_use_override,
                Account.name.label("account_name"),
                AccountPrefs.emoji.label("account_emoji"),
                sa_func.count(Message.id).label("total_count"),
                sa_func.count(
                    case((Message.is_seen.is_(False), Message.id))
                ).label("unread_count"),
            )
            .select_from(UnifiedViewFolder)
            .join(UnifiedView, UnifiedView.id == UnifiedViewFolder.view_id)
            .join(Folder, Folder.id == UnifiedViewFolder.folder_id)
            .join(Account, Folder.account_id == Account.id)
            .outerjoin(FolderPrefs, Folder.id == FolderPrefs.folder_id)
            .outerjoin(AccountPrefs, Account.id == AccountPrefs.account_id)
            .outerjoin(
                Message,
                (Message.folder_id == Folder.id) & Message.expunged_at.is_(None),
            )
            .where(
                Account.is_active.is_(True), Folder.deleted_at.is_(None),
                UnifiedView.user_id == user_id, scope.account_filter(Account.id),
            )
            .group_by(
                UnifiedViewFolder.view_id, Folder.id, FolderPrefs.special_use_override,
                Account.name, AccountPrefs.emoji,
            )
            .order_by(Account.name, Folder.imap_name)
        )
        rows = list((await session.execute(stmt)).all())

        # A glacier membership row never joins the query above (its
        # folder_id is synthetic, not a Folder row -- D2) and would
        # silently vanish from every view that includes it without this
        # arm (design section 4.5).
        glacier_stmt = (
            select(
                UnifiedViewFolder.view_id,
                AccountPrefs.account_id,
                AccountPrefs.glacier_folder_id,
                Account.name.label("account_name"),
                AccountPrefs.emoji.label("account_emoji"),
                sa_func.count(GlacierMessage.id).label("total_count"),
                sa_func.count(
                    case((GlacierMessage.is_seen.is_(False), GlacierMessage.id))
                ).label("unread_count"),
            )
            .select_from(UnifiedViewFolder)
            .join(UnifiedView, UnifiedView.id == UnifiedViewFolder.view_id)
            .join(AccountPrefs, AccountPrefs.glacier_folder_id == UnifiedViewFolder.folder_id)
            .join(Account, Account.id == AccountPrefs.account_id)
            .outerjoin(
                GlacierMessage,
                (GlacierMessage.folder_id == UnifiedViewFolder.folder_id)
                & GlacierMessage.visible_at.is_not(None),
            )
            .where(
                AccountPrefs.glacier_enabled.is_(True), Account.is_active.is_(True),
                UnifiedView.user_id == user_id, scope.account_filter(Account.id),
            )
            .group_by(
                UnifiedViewFolder.view_id, AccountPrefs.account_id,
                AccountPrefs.glacier_folder_id, Account.name, AccountPrefs.emoji,
            )
        )
        glacier_rows = list((await session.execute(glacier_stmt)).all())

    members: dict[uuid.UUID, list[tuple[UnifiedFolderSource, int, int]]] = {}
    for view_id, folder, override, account_name, account_emoji, total, unread in rows:
        members.setdefault(view_id, []).append((
            UnifiedFolderSource(
                account_id=folder.account_id,
                account_name=account_display_name(account_name),
                account_emoji=account_emoji,
                folder_id=folder.id,
                imap_name=folder.imap_name,
                special_use=effective_role_of(folder.special_use, override),
            ),
            total,
            unread,
        ))
    for view_id, account_id, glacier_folder_id, account_name, account_emoji, total, unread in (
        glacier_rows
    ):
        assert glacier_folder_id is not None  # joined on equality
        members.setdefault(view_id, []).append((
            UnifiedFolderSource(
                account_id=account_id,
                account_name=account_display_name(account_name),
                account_emoji=account_emoji,
                folder_id=glacier_folder_id,
                imap_name="Glacier",
                special_use=None,
            ),
            total,
            unread,
        ))

    return [
        UnifiedFolderResponse(
            id=view.id,
            unified_name=view.name,
            emoji=view.emoji,
            folders=[source for source, _, _ in members.get(view.id, [])],
            total_count=sum(total for _, total, _ in members.get(view.id, [])),
            unread_count=sum(unread for _, _, unread in members.get(view.id, [])),
        )
        for view in views
    ]


def _view_response(view: UnifiedView) -> UnifiedViewResponse:
    return UnifiedViewResponse(
        id=view.id, name=view.name, emoji=view.emoji, position=view.position,
    )


def _clean_emoji(emoji: str | None) -> str | None:
    return emoji.strip() or None if emoji is not None else None


@unified_router.post("/views", response_model=UnifiedViewResponse, status_code=201)
async def create_unified_view(
    request: UnifiedViewCreate, scope: Scope = Depends(current_scope),
) -> UnifiedViewResponse:
    """Create an empty view of the caller's, placed last in their sidebar.
    409 if they already have one of that name -- a view is addressed by its
    name in the mail URL."""
    user_id = scope.require_user()
    name = request.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="A unified view needs a name")

    db = get_db_connection()
    async with db.session() as session:
        last = await session.scalar(
            select(sa_func.max(UnifiedView.position)).where(UnifiedView.user_id == user_id)
        )
        view = UnifiedView(
            id=uuid.uuid4(), name=name, emoji=_clean_emoji(request.emoji),
            position=(last + 1) if last is not None else 0, user_id=user_id,
        )
        session.add(view)
        try:
            await session.flush()
        except IntegrityError as exc:
            raise HTTPException(
                status_code=409, detail=f"A unified view named {name!r} already exists",
            ) from exc
        response = _view_response(view)

    await announce_views_changed(scope.require_user())
    return response


@unified_router.patch("/views/{view_id}", response_model=UnifiedViewResponse)
async def update_unified_view(
    view_id: uuid.UUID, request: UnifiedViewUpdate, scope: Scope = Depends(current_scope),
) -> UnifiedViewResponse:
    """Rename a view, or set or clear its emoji (an explicit null)."""
    values = request.model_dump(exclude_unset=True)
    if not values:
        raise HTTPException(status_code=400, detail="No fields to update")
    if "name" in values:
        name = (values["name"] or "").strip()
        if not name:
            raise HTTPException(status_code=400, detail="A unified view needs a name")
        values["name"] = name
    if "emoji" in values:
        values["emoji"] = _clean_emoji(values["emoji"])

    db = get_db_connection()
    async with db.session() as session:
        view = await _owned_view(session, scope, view_id)
        for key, value in values.items():
            setattr(view, key, value)
        try:
            await session.flush()
        except IntegrityError as exc:
            raise HTTPException(
                status_code=409,
                detail=f"A unified view named {values.get('name')!r} already exists",
            ) from exc
        response = _view_response(view)

    await announce_views_changed(scope.require_user())
    return response


@unified_router.delete("/views/{view_id}", status_code=204)
async def delete_unified_view(
    view_id: uuid.UUID, scope: Scope = Depends(current_scope),
) -> None:
    """Delete a view. Only the grouping goes: its folders and every message
    in them are untouched, as is their membership of any other view."""
    db = get_db_connection()
    async with db.session() as session:
        view = await _owned_view(session, scope, view_id)
        await session.delete(view)

    await announce_views_changed(scope.require_user())


# --- Messages ---


@unified_router.get("/mails", response_model=MessageListResponse)
async def list_unified_messages(
    folder_name: str = Query(description="Name of the unified view to list"),
    before: uuid.UUID | None = Query(
        default=None,
        description="Cursor: UUID of last message in previous page -- fetches older",
    ),
    limit: int = Query(
        default=50, ge=1, le=1000,
        description=(
            "Rows per page. The ceiling is high enough for a client to re-read "
            "everything it has loaded in one request rather than page by page."
        ),
    ),
    # Annotated, not `= Query(default=...)` -- tests in tests/pg call this
    # function directly, where a bare Query default would arrive as a
    # truthy descriptor object rather than its default value.
    threaded: Annotated[bool, Query(description="One row per conversation")] = False,
    is_seen: Annotated[bool | None, Query(description="Only read, or only unread")] = None,
    after: Annotated[
        uuid.UUID | None,
        Query(description="Cursor: UUID of first message in previous page -- fetches newer"),
    ] = None,
    around: Annotated[
        uuid.UUID | None,
        Query(description="Centre a fresh page on this message -- see the account list"),
    ] = None,
    since: Annotated[datetime | None, Query()] = None,
    scope: Scope = Depends(current_scope),
) -> MessageListResponse:
    """
    One of the caller's views' messages, newest first, across every member
    folder and account of theirs. Pages, threads (a conversation spanning
    two member folders is one row) and filters exactly as GET
    /accounts/{id}/messages does -- both go through the same list code. 404
    for a view name the caller does not have.
    """
    user_id = scope.require_user()
    db = get_db_connection()
    async with db.session() as session:
        view_id = await session.scalar(
            select(UnifiedView.id).where(
                UnifiedView.name == folder_name, UnifiedView.user_id == user_id,
            )
        )
        if view_id is None:
            raise HTTPException(status_code=404, detail="Unified view not found")
        return await list_message_page(
            session, account_id=None, folder_id=None,
            folder_scope=member_folder_ids(view_id, scope.account_ids),
            threaded=threaded, is_seen=is_seen, since=since,
            before=before, after=after, around=around, limit=limit,
        )


# --- View order ---


async def _names_in_order(session: AsyncSession, user_id: uuid.UUID | None) -> list[str]:
    result = await session.execute(
        select(UnifiedView.name)
        .where(UnifiedView.user_id == user_id)
        .order_by(UnifiedView.position, UnifiedView.name)
    )
    return list(result.scalars().all())


@unified_router.get("/folder-order", response_model=UnifiedFolderOrderResponse)
async def get_unified_folder_order(
    scope: Scope = Depends(current_scope),
) -> UnifiedFolderOrderResponse:
    """The caller's views' sidebar order, by name."""
    user_id = scope.require_user()
    db = get_db_connection()
    async with db.session() as session:
        return UnifiedFolderOrderResponse(order=await _names_in_order(session, user_id))


@unified_router.put("/folder-order", response_model=UnifiedFolderOrderResponse)
async def set_unified_folder_order(
    request: UnifiedFolderOrderUpdate, scope: Scope = Depends(current_scope),
) -> UnifiedFolderOrderResponse:
    """Save the caller's views' sidebar order. Names that match no view are ignored;
    a view the request leaves out keeps its relative place after the ones
    it names."""
    user_id = scope.require_user()
    db = get_db_connection()
    async with db.session() as session:
        views = {
            v.name: v
            for v in (await session.execute(
                select(UnifiedView)
                .where(UnifiedView.user_id == user_id)
                .order_by(UnifiedView.position, UnifiedView.name)
            )).scalars().all()
        }
        named = [n for n in dict.fromkeys(request.order) if n in views]
        rest = [n for n in views if n not in set(named)]
        ordered: list[Any] = [*named, *rest]
        for position, name in enumerate(ordered):
            views[name].position = position
        await session.flush()
        order = await _names_in_order(session, user_id)

    await announce_views_changed(user_id)
    return UnifiedFolderOrderResponse(order=order)

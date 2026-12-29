"""
API dependency accessors.

Provides access to database repositories and services initialized during
lifespan, and the caller's identity: current_scope() is what every route
and MCP tool asks for before touching a user's data (see auth/scope.py for
the rules it carries). The SSE endpoint builds the same Scope from the
principal itself, again whenever ownership changes (api/events.py).
"""

from __future__ import annotations

from fastapi import Depends, HTTPException

from mail_verdict.auth.devices import current_device
from mail_verdict.auth.principal import Principal, current_principal
from mail_verdict.auth.scope import Scope
from mail_verdict.database.connection import get_db_connection
from mail_verdict.database.repository import (
    AccountPrefsRepository,
    AlertRepository,
    AttachmentRepository,
    FolderPrefsRepository,
    FolderRepository,
    MessageRepository,
    PushSubscriptionRepository,
    SyncNotificationRepository,
    TagRepository,
    VerdictRepository,
)
from mail_verdict.seal.errors import PersonLocked
from mail_verdict.seal.keys import bind_keys


def get_message_repo() -> MessageRepository:
    """Get MessageRepository using the global DB connection."""
    return MessageRepository(get_db_connection())


def get_verdict_repo() -> VerdictRepository:
    """Get VerdictRepository using the global DB connection."""
    return VerdictRepository(get_db_connection())


def get_folder_repo() -> FolderRepository:
    """Get FolderRepository using the global DB connection."""
    return FolderRepository(get_db_connection())


def get_attachment_repo() -> AttachmentRepository:
    """Get AttachmentRepository using the global DB connection."""
    return AttachmentRepository(get_db_connection())


def get_tag_repo() -> TagRepository:
    """Get TagRepository using the global DB connection."""
    return TagRepository(get_db_connection())


def get_account_prefs_repo() -> AccountPrefsRepository:
    """Get AccountPrefsRepository using the global DB connection."""
    return AccountPrefsRepository(get_db_connection())


def get_folder_prefs_repo() -> FolderPrefsRepository:
    """Get FolderPrefsRepository using the global DB connection."""
    return FolderPrefsRepository(get_db_connection())


def get_sync_notification_repo() -> SyncNotificationRepository:
    """Get SyncNotificationRepository using the global DB connection."""
    return SyncNotificationRepository(get_db_connection())


def get_alert_repo() -> AlertRepository:
    """Get AlertRepository using the global DB connection."""
    return AlertRepository(get_db_connection())


def get_push_subscription_repo() -> PushSubscriptionRepository:
    """Get PushSubscriptionRepository using the global DB connection."""
    return PushSubscriptionRepository(get_db_connection())


def require_principal() -> Principal:
    """The signed-in caller. 401 if the request carries none -- which the gate
    in front of /api and /mcp makes impossible there, so reaching this means
    code ran outside a request (or a test app without the gate)."""
    principal = current_principal()
    if principal is None:
        raise HTTPException(status_code=401, detail="not_authenticated")
    return principal


async def scope_even_locked() -> Scope:
    """
    current_scope() for the few routes that work for somebody who is locked:
    unlocking itself, and managing the server. What such a route reads of
    their content still raises PersonLocked, answered like everywhere else.
    """
    device = current_device()
    if device is not None and not device.confirmed:
        raise PersonLocked("the device session was not checked")
    scope = await Scope.for_principal(get_db_connection(), require_principal())
    bind_keys(scope.keys)
    return scope


async def current_scope() -> Scope:
    """
    The caller's Scope: who they are and which accounts they own.

    A FastAPI dependency (`scope: Scope = Depends(current_scope)`), resolved
    once per request; MCP tools await it directly. It also binds the caller's
    keys, so what the rest of the request reads of theirs comes back opened.

    Raises:
        PersonLocked: The caller is locked; api/locked.py answers it
    """
    scope = await scope_even_locked()
    if scope.keys is None:
        raise PersonLocked("the person's keys are locked")
    return scope


async def require_admin(scope: Scope = Depends(scope_even_locked)) -> Scope:
    """The caller's scope, refusing (403) anyone who is not admin. Managing the
    server does not depend on the admin's own mail being unlocked."""
    scope.require_admin()
    return scope

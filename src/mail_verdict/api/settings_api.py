"""
Settings API endpoints.

GET /api/settings — the caller's settings by category
GET /api/settings/schema — every key's scope (admin or user) and type
GET /api/settings/{category} — single category
PUT /api/settings/{category} — update category (merge)
POST /api/settings/import — bulk import (admin)
GET /api/settings/providers — which provider keys are configured, the
    health of every AI task's circuit breaker, and the token usage export
    (admin)

A key is either the instance's (admin) or each user's own (user) -- see
SETTING_SCOPE in settings/defaults.py. A read shows an admin every key (the
instance's, plus their own values of the user keys) and anyone else only
their user keys; a category with none of those is refused to them. A write
puts user keys into the caller's own values and instance keys into the
instance's, which only an admin may change.

A provider API key is a write-only extension of the JSON any category
accepts: PUT anthropic_api_key / openai_api_key / custom_api_key
(plaintext, encrypted and stored on write, shared across whichever
category names that provider -- see settings/credentials.py), and every
read reports only anthropic_api_key_configured / anthropic_api_key_hint
(and the other providers' equivalents). This is matched by field shape
(_CREDENTIAL_FIELD_PATTERN below) rather than by which category the
request names, so a key-shaped field is stripped -- never merged into a
category's JSONB blob, never returned -- whichever category it is sent
to or read from, not only "ai". The Elasticsearch key of the token usage
export is written the same way, as elastic_usage_api_key, and reported
only by GET /api/settings/providers.

A write to "semantic" that changes model, provider or base_url freezes the
identity that was actually serving search into active_model/active_provider
/active_base_url first -- see _freeze_active_embedding_identity. The
worker's backfill reconciler advances those to match once coverage under
the new identity completes (embeddings/worker.py's _maybe_cutover).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import or_, select

from mail_verdict.api.account_order import narrow_account_order
from mail_verdict.api.ai_providers import from_a_person, store_answers
from mail_verdict.api.assistant import provider_shown
from mail_verdict.api.deps import current_scope, require_admin
from mail_verdict.api.events import broadcast_event, get_event_ring
from mail_verdict.auth.scope import Scope, ScopeDenied
from mail_verdict.core.provider_address import provider_address
from mail_verdict.database.connection import get_db_connection
from mail_verdict.database.models import CircuitBreakerState
from mail_verdict.embeddings.provider import (
    resolve_active_embedding_model,
    resolve_active_embedding_provider,
)
from mail_verdict.settings import SETTING_DEFAULTS, SettingCategory, get_settings_service
from mail_verdict.settings.ai_validation import (
    AI_TASK_CATEGORIES,
    validate_ai_settings,
    validate_assistant_settings,
    validate_semantic_settings,
)
from mail_verdict.settings.credentials import (
    CREDENTIAL_ENV_VARS,
    PROVIDER_ENV_VARS,
    EncryptionUnavailableError,
    get_provider_credential_repo,
)
from mail_verdict.settings.defaults import schema as settings_schema
from mail_verdict.settings.defaults import user_keys
from mail_verdict.settings.orders_validation import validate_orders_settings
from mail_verdict.settings.service import AdminSettingError
from mail_verdict.usage.export import CREDENTIAL as USAGE_EXPORT_CREDENTIAL
from mail_verdict.usage.export import export_status

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/settings", tags=["settings"])

_VALID_CATEGORIES = {cat.value for cat in SettingCategory}
# A raw provider key (e.g. "openai_api_key") or its computed status (the
# "_configured"/"_hint" suffix a GET reports instead -- see
# _ai_credential_status below), matched by NAME SHAPE rather than by an
# enumerated per-category list. Stripped from every category's write and
# read alike, including a field for a provider not (yet) in
# PROVIDER_ENV_VARS -- there is no list of categories to keep in sync with
# reality here; a key-shaped field is never persisted or returned,
# whichever category it arrives on and whichever provider it names.
_CREDENTIAL_FIELD_PATTERN = re.compile(r"^\w+_api_key(_configured|_hint)?$")


def _strip_credential_shaped_fields(data: dict[str, Any]) -> dict[str, Any]:
    """
    Drop every field shaped like a provider key or its computed status
    from a settings dict, whichever category it belongs to.

    Applied on every write (so nothing credential-shaped is ever merged
    into a category's JSONB blob) and on every read (so a value already
    sitting in a category's stored blob from before this stripping
    existed is masked too, not only a freshly written one).

    Args:
        data: A category's settings dict, incoming or outgoing

    Returns:
        data, with every key matching _CREDENTIAL_FIELD_PATTERN removed
    """
    return {k: v for k, v in data.items() if not _CREDENTIAL_FIELD_PATTERN.match(k)}


class SettingsUpdateRequest(BaseModel):
    """Request to update settings for a category."""

    data: dict[str, Any]


class SettingsImportRequest(BaseModel):
    """Request to bulk import settings."""

    data: dict[str, dict[str, Any]]


class ProviderKeyStatus(BaseModel):
    """Whether a provider's key is configured, and its last four characters."""

    configured: bool
    hint: str | None


class TaskBreakerStatus(BaseModel):
    """One AI task's circuit breaker, named `<provider>:<task>`."""

    name: str
    state: str
    reason: str | None
    since: datetime | None
    retry_after: datetime | None


class UsageExportStatus(BaseModel):
    """The token usage export (usage/export.py): its key, when a request
    last delivered documents, the error of the last request if it failed,
    and how many usage rows wait to be sent."""

    key: ProviderKeyStatus
    last_success_at: datetime | None
    last_error: str | None
    last_error_at: datetime | None
    pending: int


class ProvidersStatus(BaseModel):
    """What an operator needs to see about the providers in one read: the
    keys (shared by every task naming the provider), the breakers of the
    tasks that have called one, and the export of their token usage."""

    providers: dict[str, ProviderKeyStatus]
    breakers: list[TaskBreakerStatus]
    usage_export: UsageExportStatus


async def _ai_credential_status() -> dict[str, Any]:
    """Report presence + a last-four hint for every provider key, never the key."""
    cred_repo = get_provider_credential_repo()
    status: dict[str, Any] = {}
    for provider in PROVIDER_ENV_VARS:
        provider_status = await cred_repo.status(provider)
        status[f"{provider}_api_key_configured"] = provider_status["configured"]
        status[f"{provider}_api_key_hint"] = provider_status["hint"]
    return status


async def _with_ai_credential_status(data: dict[str, Any]) -> dict[str, Any]:
    """Augment an ai settings dict with credential status, in place semantics."""
    return {**data, **(await _ai_credential_status())}


async def _announce_settings_changed(category: str | None = None) -> None:
    """
    Push settings.changed to every connected viewer.

    The event carries only the category name, so a user's change of their
    own values reaches everyone's open tabs and is harmless there: a tab
    refetches its own view, which does not hold anyone else's values.

    The settings table is MailVerdict's own, with nothing upstream to fire
    a notification on a write to it -- a category changed here reaches
    another open tab only if something pushes it by hand. Broadcast rather
    than scoped to one account: a setting is not account-scoped either, so
    there is no single account_id to key the event on (see broadcast_event).

    Args:
        category: The category that changed, when one write touched only
            one -- omitted for import_settings, which may touch several
    """
    event_ring = get_event_ring()
    if event_ring is None:
        return
    data: dict[str, Any] = {"category": category} if category else {}
    await broadcast_event(get_db_connection(), event_ring, "settings.changed", data)


def _require_known_category(category: str) -> None:
    """Raise 400 for a name that is not a settings category."""
    if category not in _VALID_CATEGORIES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid category '{category}'. Valid: {sorted(_VALID_CATEGORIES)}",
        )


def _refuse_unknown_keys(category: str, data: dict[str, Any]) -> None:
    """Raise 400 for a key the category does not have. Stored, it would be
    the instance's, readable, whatever text the caller put into it."""
    if unknown := data.keys() - SETTING_DEFAULTS[SettingCategory(category)].keys():
        raise HTTPException(
            status_code=400, detail=f"Category '{category}' has no {sorted(unknown)}",
        )


def _narrow_user_values(scope: Scope, category: str, data: dict[str, Any]) -> dict[str, Any]:
    """Make the user values of a write safe to store for this caller: the
    account order keeps only accounts they own (ids the client names are
    never trusted). Everything else passes through."""
    if category == "mail" and "account_order" in data:
        return {**data, "account_order": narrow_account_order(scope, data["account_order"])}
    return data


_EMBEDDING_IDENTITY_FIELDS = ("model", "provider", "base_url")


def _freeze_active_embedding_identity(
    current: dict[str, Any], data: dict[str, Any],
) -> dict[str, Any]:
    """
    Before a write changes semantic.model, .provider or .base_url, snapshot
    whichever identity is actually serving search right now into
    active_model/active_provider/active_base_url -- so search keeps
    answering from it until the reconciler observes full coverage under
    the new one and advances them to match (embeddings/worker.py's
    _maybe_cutover). A no-op once already frozen for an in-flight
    migration another change lands on top of, and never overrides a value
    the caller set explicitly.

    Args:
        current: The semantic settings dict as it reads before this write
        data: The incoming partial update

    Returns:
        data, with active_model/active_provider/active_base_url added when
        an identity field is changing and the caller didn't already set them
    """
    changing = any(
        field in data and str(data[field] or "") != str(current.get(field) or "")
        for field in _EMBEDDING_IDENTITY_FIELDS
    )
    if not changing or "active_model" in data:
        return data
    active_provider, active_base_url = resolve_active_embedding_provider(current)
    return {
        **data,
        "active_model": resolve_active_embedding_model(current),
        "active_provider": active_provider,
        "active_base_url": active_base_url,
    }


async def _apply_credential_writes(data: dict[str, Any]) -> dict[str, Any]:
    """
    Extract and store any provider_api_key fields from a PUT body, for
    whichever category it targets -- the credential store is keyed by
    provider name, not by settings category (see settings/credentials.py:
    "custom" is one key shared by every category whose own provider field
    is set to "custom").

    An empty string clears the stored key; anything else (over)writes it.
    A key-shaped field for a provider this server doesn't know how to
    store (not in CREDENTIAL_ENV_VARS) is dropped rather than stored or
    raised on -- there is nowhere safe to put it, and the alternative is
    persisting it in the clear.

    The credential repository is only looked up when there is actually a
    known provider's key field present -- an ordinary write to a category
    with nothing credential-shaped in it (most of them, most of the time)
    must not start depending on credential infrastructure it never
    touches; get_provider_credential_repo() raises when nothing has
    initialized it, and a deployment or test that never stores a
    provider key is allowed not to.

    Returns the request data with every credential-shaped field removed,
    so none of them are ever merged into the category's JSONB blob.

    Args:
        data: Raw PUT body for any settings category

    Returns:
        data with every `<credential>_api_key` and the read-only computed
        status fields popped out

    Raises:
        HTTPException: 400 if a key is set with no ENCRYPTION_KEY configured
    """
    present = [
        provider for provider in CREDENTIAL_ENV_VARS if f"{provider}_api_key" in data
    ]
    if present:
        cred_repo = get_provider_credential_repo()
        for provider in present:
            value = data[f"{provider}_api_key"]
            try:
                if value:
                    await cred_repo.set_key(provider, str(value))
                else:
                    await cred_repo.clear_key(provider)
            except EncryptionUnavailableError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _strip_credential_shaped_fields(data)


def _view(service: Any, scope: Scope, category: str) -> dict[str, Any]:
    """A category as the caller may see it: everything for an admin (the
    instance's keys, their own values of the user keys), the user keys
    alone for anyone else."""
    if scope.is_admin:
        return dict(service.get_for_user(category, scope.user_id))
    return dict(service.get_user_keys(category, scope.user_id))


@router.get("")
async def get_all_settings(scope: Scope = Depends(current_scope)) -> dict[str, dict[str, Any]]:
    """Get the caller's settings grouped by category."""
    service = get_settings_service()
    all_settings = {
        category.value: _strip_credential_shaped_fields(_view(service, scope, category.value))
        for category in SettingCategory
        if scope.is_admin or user_keys(category.value)
    }
    if scope.is_admin:
        all_settings["ai"] = await _with_ai_credential_status(all_settings["ai"])
    return all_settings


@router.get("/schema")
async def get_schema() -> dict[str, dict[str, dict[str, str]]]:
    """Every category's keys with their scope (admin or user) and value type.

    The same for every caller: it names the keys, never holds a value. Lets
    a client show a person only the keys they may set. Registered before
    `/{category}`, which would otherwise read "schema" as a category name.
    """
    return settings_schema()


@router.get(
    "/providers", response_model=ProvidersStatus, dependencies=[Depends(require_admin)],
)
async def get_providers_status() -> ProvidersStatus:
    """Provider key presence, the circuit breakers of the AI tasks and the
    token usage export. Admin only.

    Registered before `/{category}`, which would otherwise read "providers"
    as a category name.
    """
    cred_repo = get_provider_credential_repo()
    providers = {
        provider: ProviderKeyStatus(**await cred_repo.status(provider))  # type: ignore[arg-type]
        for provider in PROVIDER_ENV_VARS
    }
    suffixes = [CircuitBreakerState.name.like(f"%:{task}") for task in AI_TASK_CATEGORIES]
    async with get_db_connection().session() as session:
        rows = (
            await session.execute(
                select(
                    CircuitBreakerState.name, CircuitBreakerState.state,
                    CircuitBreakerState.reason, CircuitBreakerState.since,
                    CircuitBreakerState.retry_after,
                )
                .where(or_(*suffixes))
                .order_by(CircuitBreakerState.name)
            )
        ).all()
    export = await export_status(get_db_connection())
    return ProvidersStatus(
        providers=providers,
        usage_export=UsageExportStatus(
            key=ProviderKeyStatus(**await cred_repo.status(USAGE_EXPORT_CREDENTIAL)),  # type: ignore[arg-type]
            last_success_at=export.last_success_at,
            last_error=export.last_error,
            last_error_at=export.last_error_at,
            pending=export.pending,
        ),
        breakers=[
            TaskBreakerStatus(
                name=row.name, state=row.state, reason=row.reason, since=row.since,
                retry_after=row.retry_after,
            )
            for row in rows
        ],
    )


@router.get("/{category}")
async def get_settings(
    category: str, scope: Scope = Depends(current_scope),
) -> dict[str, Any]:
    """Get the caller's view of a single category."""
    _require_known_category(category)
    if not scope.is_admin and not user_keys(category):
        raise ScopeDenied("admin_only")
    data = _strip_credential_shaped_fields(_view(get_settings_service(), scope, category))
    if category == "ai":
        data = await _with_ai_credential_status(data)
    return data


async def _agree_by_notice(scope: Scope, data: Mapping[str, Any]) -> None:
    """Confirming the assistant's notice in an app agrees to the provider it
    named, as long as that is still the one in use."""
    confirmed = data.get("provider_notice_acknowledged_provider")
    assistant = get_settings_service().get("assistant")
    if not confirmed or not from_a_person() or confirmed != provider_shown(assistant):
        return
    address = provider_address(str(assistant["provider"]), assistant["base_url"])
    if address is not None:
        await store_answers(scope, {address: True})


@router.put("/{category}")
async def update_settings(
    category: str, request: SettingsUpdateRequest, scope: Scope = Depends(current_scope),
) -> dict[str, Any]:
    """Update settings for a category (merge semantics): the caller's user
    keys to their own values, the instance's keys to the instance (admin
    only -- a non-admin naming one gets 403 and nothing is written)."""
    _require_known_category(category)
    user_id = scope.require_user()
    own_keys = user_keys(category)
    if not scope.is_admin and not request.data.keys() <= own_keys:
        raise ScopeDenied("admin_only")
    service = get_settings_service()
    # Applied whichever category this is: a provider key is shared across
    # categories by provider name, not scoped to "ai" (settings/
    # credentials.py), and the request body is an arbitrary dict for every
    # category alike -- nothing about the route restricts a key-shaped
    # field to arriving only where one is expected. Past the check above
    # only an admin can reach it.
    _refuse_unknown_keys(category, _strip_credential_shaped_fields(request.data))
    data = await _apply_credential_writes(request.data)
    data = _narrow_user_values(scope, category, data)

    # Validation sees the values as they will read after the write: the
    # caller's own view of the category with the request merged over it.
    current = service.get_for_user(category, user_id)
    if category == "ai":
        try:
            validate_ai_settings({**current, **data})
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # A non-admin writes only their own keys, which are switches; the
    # instance's provider and model they never write are not theirs to be
    # refused over.
    if category == "assistant" and scope.is_admin:
        try:
            validate_assistant_settings({**current, **data})
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    if category == "semantic":
        data = _freeze_active_embedding_identity(current, data)
        try:
            validate_semantic_settings({**current, **data})
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # A non-admin's write is their own keys only: the instance's model
    # settings they never write are not theirs to be refused over.
    if category == "orders":
        try:
            validate_orders_settings({**current, **data}, instance=scope.is_admin)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        result = await service.update_for_user(
            category, user_id, data, is_admin=scope.is_admin,
        )
    except AdminSettingError as exc:
        raise ScopeDenied("admin_only") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if category == "assistant":
        await _agree_by_notice(scope, data)
    await _announce_settings_changed(category)
    if not scope.is_admin:
        result = {key: result[key] for key in own_keys}
    # Defensive as well as prospective: masks a credential-shaped field
    # already sitting in this category's stored blob from before writes
    # were stripped everywhere, not only one this request just wrote.
    result = _strip_credential_shaped_fields(result)
    if category == "ai":
        result = await _with_ai_credential_status(result)
    return result


@router.post("/import")
async def import_settings(
    request: SettingsImportRequest, scope: Scope = Depends(require_admin),
) -> dict[str, dict[str, Any]]:
    """Bulk import settings as an admin (merge semantics per category): the
    instance's keys to the instance, user keys to the admin's own values.
    Never imports provider keys."""
    user_id = scope.require_user()
    invalid = set(request.data.keys()) - _VALID_CATEGORIES
    if invalid:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid categories: {sorted(invalid)}. Valid: {sorted(_VALID_CATEGORIES)}",
        )
    # A key-shaped field is stripped from every category's import payload,
    # not only "ai" -- import never stores a provider key at all (unlike a
    # PUT, which routes it to the credential store), so this is a plain
    # drop rather than a call to _apply_credential_writes.
    data = {
        category: _strip_credential_shaped_fields(cat_data)
        for category, cat_data in request.data.items()
    }
    for category, cat_data in data.items():
        _refuse_unknown_keys(category, cat_data)
    service = get_settings_service()
    if "ai" in data:
        effective = {**service.get_for_user("ai", user_id), **data["ai"]}
        try:
            validate_ai_settings(effective)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    if "assistant" in data:
        effective = {**service.get_for_user("assistant", user_id), **data["assistant"]}
        try:
            validate_assistant_settings(effective)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    if "semantic" in data:
        current = service.get_for_user("semantic", user_id)
        semantic_data = _freeze_active_embedding_identity(current, data["semantic"])
        effective = {**current, **semantic_data}
        try:
            validate_semantic_settings(effective)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        data["semantic"] = semantic_data

    if "orders" in data:
        effective = {**service.get_for_user("orders", user_id), **data["orders"]}
        try:
            validate_orders_settings(effective)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    if "mail" in data:
        data["mail"] = _narrow_user_values(scope, "mail", data["mail"])

    try:
        result = await service.bulk_import(data, user_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await _announce_settings_changed()
    result = {
        category: _strip_credential_shaped_fields(cat_data)
        for category, cat_data in result.items()
    }
    result["ai"] = await _with_ai_credential_status(result["ai"])
    return result

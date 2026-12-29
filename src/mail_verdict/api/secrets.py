"""
Secret store API: the caller's own named secrets. Values are
write-only: nothing here returns one.

GET    /api/secrets        -- ids, names and timestamps
PUT    /api/secrets        -- create or replace by name; body {"name": "...", "value": "..."}
DELETE /api/secrets/{id}   -- remove

A name is the person's own word, so it travels in bodies and never in an address.

A rule's webhook action references a secret by name in a header value
(`{{secret:NAME}}`, webhooks/spec.py). Deleting a secret a rule still
references makes that rule's next delivery fail loudly; it does not
change the rule. Not exposed through MCP: a value passing through a tool
call would be recorded by the client.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel

from mail_verdict.api.deps import current_scope
from mail_verdict.api.quiet_validation import QuietValidationRoute
from mail_verdict.auth.scope import Scope
from mail_verdict.settings.secret_store import get_secret_repo

router = APIRouter(prefix="/secrets", tags=["secrets"], route_class=QuietValidationRoute)

_MAX_VALUE_CHARS = 8192


class SecretOut(BaseModel):
    """A stored secret as the API shows it: the name, never the value."""

    id: uuid.UUID
    name: str
    created_at: datetime
    updated_at: datetime


class SecretWrite(BaseModel):
    """The one place a value travels, inbound only. Validated in the
    handler rather than by the model, because a 422 response echoes the
    rejected input."""

    name: str
    value: str


class SecretWriteResult(BaseModel):
    """Outcome of a write; `created` is false when it replaced a value."""

    name: str
    created: bool


@router.get("", response_model=list[SecretOut])
async def list_secrets(scope: Scope = Depends(current_scope)) -> list[SecretOut]:
    """The caller's stored secrets, name and timestamps, by name."""
    return [
        SecretOut(id=s.id, name=s.name, created_at=s.created_at, updated_at=s.updated_at)
        for s in await get_secret_repo().list_all(scope.require_user())
    ]


@router.put("", response_model=SecretWriteResult)
async def put_secret(
    request: SecretWrite, scope: Scope = Depends(current_scope),
) -> SecretWriteResult:
    """Create a secret or replace its value."""
    if len(request.value) > _MAX_VALUE_CHARS:
        raise HTTPException(status_code=400, detail="value is too long")
    try:
        created = await get_secret_repo().put(
            scope.require_user(), request.name, request.value,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return SecretWriteResult(name=request.name, created=created)


@router.delete("/{secret_id}", status_code=204)
async def delete_secret(
    secret_id: uuid.UUID, scope: Scope = Depends(current_scope),
) -> Response:
    """Remove a secret."""
    if not await get_secret_repo().delete(scope.require_user(), secret_id):
        raise HTTPException(status_code=404, detail="no such secret")
    return Response(status_code=204)

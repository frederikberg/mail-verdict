"""
Which AI providers a person's mail may be sent to (settings/agreements.py).

GET /api/me/ai-providers               -- the addresses in use, with the caller's answer to each
PUT /api/me/ai-providers               -- answer: {"answers": {"<address>": true | false}}
GET /api/admin/ai-providers            -- the addresses in use, with how many have not answered
POST /api/admin/ai-providers/preview   -- the same for settings that are not saved yet

An `agreed` of null is the question a client asks; until it is answered, and
after a no, the mail works without what the provider is used for. An answer
names the address the person was shown: one that is not in use is refused with
409 `provider_changed`, so nobody agrees to something they did not see.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from mail_verdict.api.deps import current_scope, require_admin
from mail_verdict.api.events import get_event_ring
from mail_verdict.auth.devices import current_device
from mail_verdict.auth.scope import Scope
from mail_verdict.auth.ways_in import DEVICE_KINDS
from mail_verdict.core.provider_address import provider_name
from mail_verdict.database.connection import get_db_connection
from mail_verdict.settings import agreements
from mail_verdict.settings.agreements import ProviderUse, Purpose
from mail_verdict.settings.credentials import get_provider_credential_repo
from mail_verdict.settings.service import get_settings_service

router = APIRouter(prefix="/me", tags=["ai-providers"])
admin_router = APIRouter(
    prefix="/admin/ai-providers", tags=["ai-providers"], dependencies=[Depends(require_admin)],
)


class AiProviderOut(BaseModel):
    """An address mail is sent to. `name` is the company behind it where it is
    a known one; `agreed` is null while the person has not answered."""

    address: str
    name: str | None
    purposes: list[Purpose]
    agreed: bool | None = None


class AiProviderAnswers(BaseModel):
    """What the person says to each address they were shown."""

    answers: dict[Annotated[str, Field(max_length=300)], bool] = Field(min_length=1, max_length=20)


class AiProviderUsage(BaseModel):
    """An address mail is sent to, and how many people have not answered."""

    address: str
    name: str | None
    purposes: list[Purpose]
    unanswered: int


class AiProviderPreview(BaseModel):
    """Settings as they would be saved: changed keys by category."""

    changes: dict[str, dict[str, Any]]


def providers_out(uses: Iterable[ProviderUse]) -> list[AiProviderOut]:
    """As the API shows them."""
    return [AiProviderOut.model_validate(use, from_attributes=True) for use in uses]


async def _of(scope: Scope) -> list[ProviderUse]:
    return await agreements.providers_of(
        get_db_connection(), get_settings_service().get, get_provider_credential_repo(),
        scope.require_user(),
    )


@router.get("/ai-providers", response_model=list[AiProviderOut])
async def list_ai_providers(scope: Scope = Depends(current_scope)) -> list[AiProviderOut]:
    """Where the caller's mail goes, or would go once they agree."""
    return providers_out(await _of(scope))


def from_a_person() -> bool:
    """Whether the request comes from a device of the person, not an agent."""
    device = current_device()
    return device is None or device.kind in DEVICE_KINDS


async def store_answers(scope: Scope, answers: dict[str, bool]) -> None:
    """Store the caller's answers and tell their other devices."""
    user_id = scope.require_user()
    await agreements.answer(get_db_connection(), user_id, answers)
    event_ring = get_event_ring()
    if event_ring is not None:
        await event_ring.add(user_id, "ai_providers.changed", {})


@router.put("/ai-providers", response_model=list[AiProviderOut])
async def answer_ai_providers(
    body: AiProviderAnswers, scope: Scope = Depends(current_scope),
) -> list[AiProviderOut]:
    """Agree to addresses, or say no. Either can be changed at any time. An
    agent has no say here: 403 `person_only`."""
    if not from_a_person():
        raise HTTPException(status_code=403, detail="person_only")
    if not body.answers.keys() <= {use.address for use in await _of(scope)}:
        raise HTTPException(status_code=409, detail="provider_changed")
    await store_answers(scope, body.answers)
    return providers_out(await _of(scope))


def _usage(uses: dict[str, list[Purpose]], counts: dict[str, int]) -> list[AiProviderUsage]:
    return [
        AiProviderUsage(
            address=address, name=provider_name(address), purposes=purposes,
            unanswered=counts[address],
        )
        for address, purposes in uses.items()
    ]


@admin_router.get("", response_model=list[AiProviderUsage])
async def ai_provider_usage() -> list[AiProviderUsage]:
    """Where everybody's mail goes, and how many have not answered."""
    read = get_settings_service().get
    uses = await agreements.addresses_in_use(read, get_provider_credential_repo())
    return _usage(uses, await agreements.unanswered(get_db_connection(), read, uses))


@admin_router.post("/preview", response_model=list[AiProviderUsage])
async def preview_ai_provider_usage(body: AiProviderPreview) -> list[AiProviderUsage]:
    """What saving these settings would mean, before they are saved. An
    address counts here whether or not its key is stored yet."""
    service = get_settings_service()
    if not body.changes.keys() <= {"ai", "semantic", "orders", "assistant"}:
        raise HTTPException(status_code=422, detail="unknown_category")
    read = agreements.with_changes(service.get, body.changes)
    uses = await agreements.addresses_in_use(read, None)
    return _usage(uses, await agreements.unanswered(get_db_connection(), read, uses))

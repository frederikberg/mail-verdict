"""
Which AI providers each person agreed their mail may be sent to.

Whoever runs the server chooses the providers; whose mail goes there is each
person's own say. An agreement is about an address (core/provider_address.py):
another model or key there needs no new one, another address does, whatever the
provider setting is called. Until somebody agreed, and after they said no, the
work of theirs that needs the provider is left out and their mail works without
it. What is asked for is worked out for every request from the settings as they
are, so nothing has to notice that they changed.

Asked before each of the four places a call leaves from: `ModelGateway`
(pipeline/context.py), the embedding of a message and of a search query
(embeddings/provider.py), and the assistant's model (assistant/model.py).
A chat on the person's own provider key needs no agreement: they chose where it
goes when they stored the key.

A row of `provider_agreements` says in plain that an address was answered, for
the number shown to whoever runs the server. The answer itself is sealed with
the person's key and names its address, so a row written or copied by somebody
else in the database agrees to nothing.

A person in custody has no device to be asked on, and the server can open their
mail by itself: their mail is prepared with the providers in use, except one they
said no to, and they are asked once they set up a device.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert

from mail_verdict.core.provider_address import provider_address, provider_name
from mail_verdict.database.models import (
    AccountOwner,
    AccountPrefs,
    KeyHolder,
    Opener,
    ProviderAgreement,
    User,
)
from mail_verdict.seal.errors import PersonLocked, SealError
from mail_verdict.seal.keys import ring_for, unlocked, unsealed
from mail_verdict.seal.types import open_stored, stored
from mail_verdict.settings.defaults import SETTING_DEFAULTS

if TYPE_CHECKING:
    from mail_verdict.database.connection import DatabaseConnection
    from mail_verdict.settings.credentials import ProviderCredentialRepository

logger = logging.getLogger(__name__)

# What a provider is used for, as a client tells the person.
Purpose = Literal["spam", "search", "orders", "assistant"]
# Reads one settings category as the instance has it.
ReadSettings = Callable[[str], Mapping[str, Any]]


class Agreed:
    """The addresses one person agreed to."""

    def __init__(
        self, addresses: Iterable[str] = (), *, everything: bool = False,
        refused: Iterable[str] = (),
    ) -> None:
        self._addresses = frozenset(addresses)
        self._everything = everything
        self._refused = frozenset(refused)

    def __contains__(self, address: str | None) -> bool:
        """Whether their mail may go there. None is a provider that sends
        nothing anywhere."""
        if address is None or address in self._addresses:
            return True
        return self._everything and address not in self._refused


@dataclass(frozen=True)
class ProviderUse:
    """One address in use and what for.

    Attributes:
        address: Where mail goes
        name: The company behind it, if it is a known one
        purposes: What for
        agreed: The person's answer; None while they gave none
    """

    address: str
    name: str | None
    purposes: list[Purpose]
    agreed: bool | None = None


@dataclass(frozen=True)
class _Habits:
    """What decides which purposes concern somebody."""

    has_accounts: bool
    spam: bool
    orders: bool
    assistant: bool
    own_key: bool

    def concerns(self, purpose: Purpose, *, own_key_applies: bool) -> bool:
        if purpose == "assistant":
            return self.assistant and not (self.own_key and own_key_applies)
        if purpose == "search" or not self.has_accounts:
            return True
        return self.spam if purpose == "spam" else self.orders


# Somebody who is only being set up: everything may concern them.
_NEWCOMER = _Habits(False, False, False, True, False)


async def _answers(
    db: DatabaseConnection, people: Collection[uuid.UUID],
) -> dict[uuid.UUID, dict[str, bool]]:
    """What each of these people answered, by address; a locked one is left out."""
    async with db.session() as session:
        rows = (await session.execute(
            select(
                ProviderAgreement.user_id, ProviderAgreement.address,
                stored(ProviderAgreement.answer).label("answer"),
            ).where(ProviderAgreement.user_id.in_(people))
        )).all()
    answers: dict[uuid.UUID, dict[str, bool]] = {}
    for user_id in people:
        ring = ring_for(user_id, frozenset())
        if ring is None:
            continue
        theirs = answers.setdefault(user_id, {})
        for row in rows:
            if row.user_id != user_id:
                continue
            try:
                with unsealed(ring):
                    answer = open_stored(ProviderAgreement.answer, row.answer)
            except PersonLocked:
                answers.pop(user_id)
                break
            except (SealError, ValueError):
                logger.warning(
                    "An agreement to an AI provider does not open with its person's key and "
                    "does not count", extra={"user_id": str(user_id)},
                )
                continue
            if answer["address"] == row.address:
                theirs[row.address] = bool(answer["agreed"])
    return answers


async def _in_custody(db: DatabaseConnection, people: Collection[uuid.UUID]) -> set[uuid.UUID]:
    """Those of them who never set up a device."""
    async with db.session() as session:
        return set(await session.scalars(
            select(Opener.user_id).where(Opener.user_id.in_(people)).group_by(Opener.user_id)
            .having(func.bool_and(Opener.kind == "custody"))
        ))


async def _agreed(
    db: DatabaseConnection, people: Collection[uuid.UUID],
) -> dict[uuid.UUID, Agreed]:
    answers = await _answers(db, people)
    custody = await _in_custody(db, people)
    return {
        user_id: Agreed(
            (address for address, agreed in theirs.items() if agreed),
            everything=user_id in custody,
            refused=(address for address, agreed in theirs.items() if not agreed),
        )
        for user_id, theirs in answers.items()
    }


async def agreed_by(db: DatabaseConnection, user_id: uuid.UUID) -> Agreed:
    """
    The addresses a person agreed to. Asked right before a call is made.

    Raises:
        PersonLocked: Nobody can say, since they are locked
    """
    agreed = (await _agreed(db, [user_id])).get(user_id)
    if agreed is None:
        raise PersonLocked("the person's keys are locked")
    return agreed


async def ready_and_agreed(
    db: DatabaseConnection, addresses: Collection[str | None],
) -> list[uuid.UUID]:
    """Everybody whose queued work may run now and may use all these
    addresses. The work of the others stays where it is, at no cost."""
    ready = unlocked().ready_people()
    if not any(addresses):
        return ready
    return [
        user_id for user_id, agreed in (await _agreed(db, ready)).items()
        if all(address in agreed for address in addresses)
    ]


async def addresses_in_use(
    read: ReadSettings, cred_repo: ProviderCredentialRepository | None,
) -> dict[str, list[Purpose]]:
    """
    Where the settings send mail, and what for.

    Args:
        read: The settings to go by
        cred_repo: Leaves out a provider nobody stored a key for, which nothing
            can be sent to; None for settings that are only being considered
    """
    ai, semantic, orders, assistant = (
        read(category) for category in ("ai", "semantic", "orders", "assistant")
    )
    tasks: list[tuple[Purpose, str, str | None, str]] = [
        ("spam", ai["provider"], ai["base_url"], ai["provider"]),
    ]
    if semantic["enabled"]:
        tasks.append(
            ("search", semantic["provider"], semantic["base_url"], semantic["provider"])
        )
        if semantic["fallback_base_url"] and semantic["fallback_model"]:
            tasks.append(
                ("search", "custom", semantic["fallback_base_url"], "embedding_fallback")
            )
    for task in ("decide", "write", "read"):
        if str(orders[f"{task}_model"] or "").strip():
            provider = orders[f"{task}_provider"]
            tasks.append(("orders", provider, orders[f"{task}_base_url"], provider))
    tasks.append(
        ("assistant", assistant["provider"], assistant["base_url"], assistant["provider"])
    )
    uses: dict[str, list[Purpose]] = {}
    for purpose, provider, base_url, credential in tasks:
        address = provider_address(str(provider), base_url)
        if address is None:
            continue
        if cred_repo is not None and not await cred_repo.resolve_key(str(credential).lower()):
            continue
        purposes = uses.setdefault(address, [])
        if purpose not in purposes:
            purposes.append(purpose)
    return uses


async def _habits(
    db: DatabaseConnection, people: Collection[uuid.UUID] | None = None,
) -> dict[uuid.UUID, _Habits]:
    """Which purposes concern each of these people, or everybody who has keys."""
    query = (
        select(
            User.id,
            func.count(AccountOwner.account_id) > 0,
            func.coalesce(func.bool_or(AccountPrefs.spam_enabled), False),
            func.coalesce(func.bool_or(AccountPrefs.orders_enabled), False),
            User.assistant_enabled,
            stored(User.assistant_api_key).is_not(None),
        )
        .join(KeyHolder, KeyHolder.id == User.id)
        .outerjoin(AccountOwner, AccountOwner.user_id == User.id)
        .outerjoin(AccountPrefs, AccountPrefs.account_id == AccountOwner.account_id)
        .where(User.parked_at.is_(None))
        .group_by(User.id)
    )
    if people is not None:
        query = query.where(User.id.in_(people))
    async with db.session() as session:
        return {row[0]: _Habits(*row[1:]) for row in await session.execute(query)}


def _own_key_applies(read: ReadSettings) -> bool:
    from mail_verdict.assistant.own_key import applies

    return applies(str(read("assistant")["provider"]))


async def providers_of(
    db: DatabaseConnection, read: ReadSettings, cred_repo: ProviderCredentialRepository,
    user_id: uuid.UUID,
) -> list[ProviderUse]:
    """The addresses in use that concern this person, with their answer to each."""
    habits = (await _habits(db, [user_id])).get(user_id, _NEWCOMER)
    answers = (await _answers(db, [user_id])).get(user_id, {})
    own_key_applies = _own_key_applies(read)
    providers = []
    for address, purposes in (await addresses_in_use(read, cred_repo)).items():
        theirs = [p for p in purposes if habits.concerns(p, own_key_applies=own_key_applies)]
        if theirs:
            providers.append(ProviderUse(
                address, provider_name(address), theirs, answers.get(address),
            ))
    return providers


async def providers_for_a_newcomer(
    read: ReadSettings, cred_repo: ProviderCredentialRepository,
) -> list[ProviderUse]:
    """The addresses in use, for the screen on which somebody sets themselves up."""
    return [
        ProviderUse(address, provider_name(address), purposes)
        for address, purposes in (await addresses_in_use(read, cred_repo)).items()
    ]


async def unanswered(
    db: DatabaseConnection, read: ReadSettings, uses: Mapping[str, list[Purpose]],
) -> dict[str, int]:
    """
    How many people have not answered for each address in `uses`. Numbers only:
    the names, and what somebody answered, are not for whoever runs the server.
    """
    habits = await _habits(db)
    custody = await _in_custody(db, habits)
    own_key_applies = _own_key_applies(read)
    async with db.session() as session:
        answered = {
            (row.user_id, row.address)
            for row in await session.execute(
                select(ProviderAgreement.user_id, ProviderAgreement.address)
            )
        }
    return {
        address: sum(
            1 for user_id, theirs in habits.items()
            if user_id not in custody and (user_id, address) not in answered
            and any(theirs.concerns(p, own_key_applies=own_key_applies) for p in purposes)
        )
        for address, purposes in uses.items()
    }


async def answer(db: DatabaseConnection, user_id: uuid.UUID, answers: Mapping[str, bool]) -> None:
    """
    Store what the person whose keys are bound says to each address.

    Mail whose spam check was left out for want of an agreement is checked now:
    its run goes back to waiting, from where it follows the message's embedding
    as it would have on arrival (pipeline/enqueue.py). A mail the person has
    filed since is judged and stays where it is (pipeline/runner.py).
    """
    async with db.session() as session:
        for address, agreed in answers.items():
            row = insert(ProviderAgreement).values(
                user_id=user_id, address=address,
                answer={"address": address, "agreed": agreed},
            )
            await session.execute(row.on_conflict_do_update(
                index_elements=["user_id", "address"],
                set_={"answer": row.excluded.answer, "answered_at": func.now()},
            ))
        if any(answers.values()):
            await session.execute(
                text(
                    "UPDATE pipeline_runs SET status = 'waiting', attempts = 0 "
                    "WHERE user_id = :user_id AND awaits_agreement AND status = 'done'"
                ),
                {"user_id": user_id},
            )


def with_changes(
    read: ReadSettings, changes: Mapping[str, Mapping[str, Any]],
) -> ReadSettings:
    """The settings as they would read after a write that was not made."""
    return lambda category: {
        **SETTING_DEFAULTS[category], **read(category), **changes.get(category, {}),
    }

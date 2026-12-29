"""
A new mail account can send under a name at once (accounts/provision.py):
its default address is a sign-in name that is an address, its name is the
one the owner's other addresses use, else the owner's own name where it is
a person's -- never a login or an install's placeholder.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.accounts.provision import create_mail_account
from mail_verdict.api.accounts import create_account
from mail_verdict.api.schemas import AccountCreateRequest
from mail_verdict.auth.scope import Scope
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Identity
from mail_verdict.seal.keys import bind_keys
from tests.helpers.sealed_pg import TEST_KEYS


async def _user(session: AsyncSession, display_name: str) -> uuid.UUID:
    user_id = uuid.uuid4()
    await session.execute(
        text("INSERT INTO users (id, display_name, content_version) VALUES (:id, :name, 1)"),
        {"id": user_id, "name": display_name},
    )
    return user_id


async def _new(
    session: AsyncSession, owner: uuid.UUID, *, imap_user: str, smtp_user: str | None,
) -> Identity | None:
    made = await create_mail_account(
        session, owner=owner, name=f"acct-{uuid.uuid4()}", imap_host="imap.example.com",
        imap_port=993, imap_user=imap_user, imap_password="pw",
        smtp_host="smtp.example.com" if smtp_user else None, smtp_port=587, smtp_user=smtp_user,
        smtp_password="pw", is_active=False,
    )
    return made.identity


@pytest.mark.asyncio
async def test_the_name_comes_from_the_owners_other_addresses_else_their_own_name(
    migrated_db: DatabaseConnection,
) -> None:
    async with migrated_db.session() as session:
        person = await _user(session, "Jane Q Doe")
        placeholder = await _user(session, "Owner")
        login = await _user(session, "jdoe")

        bind_keys(TEST_KEYS.ring_of_everything(person))
        first = await _new(session, person, imap_user="jane@example.com", smtp_user=None)
        assert first is not None and first.is_default
        assert (first.email, first.display_name) == ("jane@example.com", "Jane Q Doe")
        first.display_name = "Jane Doe"
        await session.flush()
        second = await _new(
            session, person, imap_user="jane", smtp_user="jane@icloud.example",
        )
        assert second is not None
        assert (second.email, second.display_name) == ("jane@icloud.example", "Jane Doe")

        for nobody in (placeholder, login):
            bind_keys(TEST_KEYS.ring_of_everything(nobody))
            nameless = await _new(session, nobody, imap_user="x@example.com", smtp_user=None)
            assert nameless is not None and nameless.display_name is None
        bind_keys(TEST_KEYS.ring_of_everything(person))
        assert await _new(session, person, imap_user="jane", smtp_user=None) is None
        await session.rollback()


@pytest.mark.asyncio
async def test_an_account_added_through_the_api_has_a_default_address(
    migrated_db: DatabaseConnection,
) -> None:
    async with migrated_db.session() as session:
        owner = await _user(session, "Max Mustermann")
    scope = Scope(user_id=owner, is_admin=False)
    bind_keys(TEST_KEYS.ring_of_everything(owner))

    made = await create_account(
        AccountCreateRequest(
            name="Mail", imap_host="imap.example.com", imap_user="max@example.com",
            imap_password="pw", smtp_host="smtp.example.com", smtp_port=587, is_active=False,
        ),
        scope=scope,
    )

    async with migrated_db.session() as session:
        identities = (
            await session.scalars(select(Identity).where(Identity.account_id == made.id))
        ).all()
    assert [(i.email, i.display_name, i.is_default) for i in identities] == [
        ("max@example.com", "Max Mustermann", True),
    ]

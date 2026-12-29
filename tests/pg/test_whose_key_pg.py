"""
With several people and accounts in one database, what one person writes is
sealed and looked up with their own keys, whoever acted before them and
whatever the others call their things.
"""

from __future__ import annotations

import os
import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from mail_verdict.api.identities import _owned_identity, resolve_send_from_addr
from mail_verdict.api.unified import _names_in_order, _owned_view, list_unified_messages
from mail_verdict.auth.scope import Scope, ScopeDenied
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import (
    Account,
    Folder,
    Identity,
    MailTag,
    Message,
    TagSource,
    UnifiedView,
    UnifiedViewFolder,
)
from mail_verdict.database.repository import TagRepository
from mail_verdict.seal.codec import SealKey, key_id_of
from mail_verdict.seal.keys import KeySet, Vault, unlocked
from mail_verdict.seal.types import stored
from tests.helpers.mail_rows import insert_row
from tests.helpers.pipeline_pg import insert_user
from tests.helpers.sealed_pg import TEST_KEYS


async def _person_with_two_accounts(
    db: DatabaseConnection,
) -> tuple[uuid.UUID, list[uuid.UUID]]:
    """A person, and one mail in the inbox of each of their two accounts."""
    user_id = await insert_user(db)
    mails = []
    async with db.session() as session:
        for _ in range(2):
            account_id, folder_id, mail_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
            await insert_row(
                session, Account, id=account_id, name="Work", key_holder_id=user_id,
            )
            await insert_row(
                session, Folder, id=folder_id, account_id=account_id, imap_name="INBOX",
            )
            await insert_row(
                session, Message, id=mail_id, account_id=account_id, folder_id=folder_id,
                imap_uid=1, thread_id=mail_id, subject=f"For {user_id}",
            )
            mails.append(mail_id)
    return user_id, mails


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [0, 1])
async def test_each_person_uses_their_own_key_whoever_came_first(
    migrated_db: DatabaseConnection, first: int,
) -> None:
    people = [await _person_with_two_accounts(migrated_db) for _ in range(2)]
    ordered = [people[first], people[1 - first]]
    tags = TagRepository(migrated_db)

    for user_id, mails in ordered:
        scope = await Scope.for_user(migrated_db, user_id)
        with scope.unsealed():
            async with migrated_db.session() as session:
                view = UnifiedView(user_id=user_id, name="Both", position=0)
                session.add(view)
                await session.flush()
                for mail_id in mails:
                    folder_id = await session.scalar(
                        select(Message.folder_id).where(Message.id == mail_id)
                    )
                    session.add(UnifiedViewFolder(view_id=view.id, folder_id=folder_id))
            for mail_id in mails:
                await tags.add_tag(mail_id, "tax", TagSource.USER)

    for user_id, mails in reversed(ordered):
        scope = await Scope.for_user(migrated_db, user_id)
        vault = unlocked().vault_of(user_id)
        assert vault is not None and vault.person is not None
        with scope.unsealed():
            async with migrated_db.session() as session:
                assert await _names_in_order(session, user_id) == ["Both"]
                sealed_with = await session.execute(
                    select(MailTag.user_id, stored(MailTag.tag_name).label("raw")).where(
                        MailTag.mail_id.in_(mails)
                    )
                )
                assert {
                    (row.user_id, key_id_of(row.raw, "mail_tag.tag_name")) for row in sealed_with
                } == {(user_id, vault.person.current.key_id)}
            page = await list_unified_messages(
                folder_name="Both", before=None, limit=50, scope=scope,
            )
            assert {m.id for m in page.messages} == set(mails)
            assert {m.subject for m in page.messages} == {f"For {user_id}"}
            for mail_id in mails:
                assert [t.tag_name for t in await tags.get_tags_for_mail(mail_id)] == ["tax"]
                assert await tags.remove_tag(mail_id, "tax") is True


@pytest.mark.asyncio
async def test_what_is_another_persons_is_refused_before_it_is_opened(
    migrated_db: DatabaseConnection,
) -> None:
    """It does not open with the caller's keys, so whose it is has to be asked
    first: the answer is 403 (400 for a sender of another account), not an
    error of the server's."""
    (owner, _), (other, _) = [await _person_with_two_accounts(migrated_db) for _ in range(2)]
    theirs = await Scope.for_user(migrated_db, owner)
    account_id = next(iter(theirs.account_ids))
    async with migrated_db.session() as session:
        identity_id = await insert_row(
            session, Identity, user_id=owner, account_id=account_id, email="a@example.com",
        )
        view_id = await insert_row(
            session, UnifiedView, user_id=owner, name="Theirs", position=0,
        )

    scope = await Scope.for_user(migrated_db, other)
    with scope.unsealed():
        async with migrated_db.session() as session:
            with pytest.raises(ScopeDenied):
                await _owned_identity(session, scope, identity_id)
            with pytest.raises(HTTPException) as view_refused:
                await _owned_view(session, scope, view_id)
            with pytest.raises(HTTPException) as sender_refused:
                await resolve_send_from_addr(
                    session, next(iter(scope.account_ids)), identity_id,
                )
    assert (view_refused.value.status_code, sender_refused.value.status_code) == (403, 400)


@pytest.mark.asyncio
async def test_rows_seeded_after_a_persons_keys_were_replaced_are_theirs(
    migrated_db: DatabaseConnection,
) -> None:
    """A test that takes a person's keys from a keeper leaves them to every
    later test of the run: rows seeded from then on have to open, and be
    found, for a request of that person."""
    user_id, (mail_id, _) = await _person_with_two_accounts(migrated_db)
    async with migrated_db.session() as session:
        await insert_row(
            session, MailTag, user_id=user_id, mail_id=mail_id, tag_name="before",
            source=TagSource.USER,
        )
    TEST_KEYS.adopt(user_id, Vault(KeySet(SealKey.generate()), {}, os.urandom(32)))
    async with migrated_db.session() as session:
        await insert_row(
            session, MailTag, user_id=user_id, mail_id=mail_id, tag_name="after",
            source=TagSource.USER,
        )

    scope = await Scope.for_user(migrated_db, user_id)
    tags = TagRepository(migrated_db)
    with scope.unsealed():
        assert {t.tag_name for t in await tags.get_tags_for_mail(mail_id)} == {"before", "after"}
        assert await tags.remove_tag(mail_id, "after") is True

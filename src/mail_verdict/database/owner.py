"""
Whose row it is, for an INSERT that knows the account and not the person.

Every owned table names its person in `user_id`. Code that holds a Scope writes
`scope.require_user()`; code that was handed an account id writes
`user_id=owner_of(account_id)`.
"""

from __future__ import annotations

import uuid

from sqlalchemy import ScalarSelect, func, select
from sqlalchemy.sql.elements import ColumnElement

from mail_verdict.database.models import (
    AccountOwner,
    AccountPrefs,
    DavAccountOwner,
    DavCollection,
    DavObject,
    Folder,
    GlacierMessage,
    Message,
)


def owner_of(account_id: uuid.UUID) -> ScalarSelect[uuid.UUID]:
    """The owner of a mail account, as part of a statement."""
    return select(AccountOwner.user_id).where(
        AccountOwner.account_id == account_id
    ).scalar_subquery()


def owner_of_dav(dav_account_id: uuid.UUID) -> ScalarSelect[uuid.UUID]:
    """The owner of a calendar and contacts account, as part of a statement."""
    return select(DavAccountOwner.user_id).where(
        DavAccountOwner.dav_account_id == dav_account_id
    ).scalar_subquery()


def account_of_folder(folder_id: uuid.UUID) -> ColumnElement[uuid.UUID]:
    """The mail account a folder is in, as part of a statement. The folder an
    archive is shown as is no row of `folders`; its account names it."""
    return func.coalesce(
        select(Folder.account_id).where(Folder.id == folder_id).scalar_subquery(),
        select(AccountPrefs.account_id).where(
            AccountPrefs.glacier_folder_id == folder_id
        ).scalar_subquery(),
    )


def owner_of_folder(folder_id: uuid.UUID) -> ScalarSelect[uuid.UUID]:
    """The owner of the mail account a folder is in, as part of a statement."""
    return select(AccountOwner.user_id).where(
        AccountOwner.account_id == account_of_folder(folder_id)
    ).scalar_subquery()


def account_of_message(message_id: uuid.UUID) -> ColumnElement[uuid.UUID]:
    """The mail account a message is in, archived or not, as part of a statement."""
    return func.coalesce(
        select(Message.account_id).where(Message.id == message_id).scalar_subquery(),
        select(GlacierMessage.account_id).where(
            GlacierMessage.id == message_id
        ).scalar_subquery(),
    )


def owner_of_collection(collection_id: uuid.UUID) -> ScalarSelect[uuid.UUID]:
    """The owner of the DAV account a calendar or address book is in, as part
    of a statement."""
    return (
        select(DavAccountOwner.user_id)
        .join(DavCollection, DavCollection.account_id == DavAccountOwner.dav_account_id)
        .where(DavCollection.id == collection_id)
        .scalar_subquery()
    )


def owner_of_object(object_id: uuid.UUID) -> ScalarSelect[uuid.UUID]:
    """The owner of the DAV account an event or contact is in, as part of a
    statement."""
    return (
        select(DavAccountOwner.user_id)
        .join(DavObject, DavObject.account_id == DavAccountOwner.dav_account_id)
        .where(DavObject.id == object_id)
        .scalar_subquery()
    )


def owner_of_message(message_id: uuid.UUID) -> ScalarSelect[uuid.UUID]:
    """The owner of the mail account a message is in, as part of a statement."""
    return select(AccountOwner.user_id).where(
        AccountOwner.account_id == account_of_message(message_id)
    ).scalar_subquery()

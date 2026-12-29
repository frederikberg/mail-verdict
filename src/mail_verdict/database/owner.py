"""
Whose row it is, for an INSERT that knows the account and not the person.

Every owned table names its person in `user_id`. Code that holds a Scope writes
`scope.require_user()`; code that was handed an account id writes
`user_id=owner_of(account_id)`.
"""

from __future__ import annotations

import uuid

from sqlalchemy import ScalarSelect, select

from mail_verdict.database.models import AccountOwner, DavAccountOwner, Folder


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


def owner_of_folder(folder_id: uuid.UUID) -> ScalarSelect[uuid.UUID]:
    """The owner of the mail account a folder is in, as part of a statement."""
    return (
        select(AccountOwner.user_id)
        .join(Folder, Folder.account_id == AccountOwner.account_id)
        .where(Folder.id == folder_id)
        .scalar_subquery()
    )

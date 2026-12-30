"""
PostIMAP consumer contract version handshake.

The contract version is a fact about the code -- what this release of
MailVerdict was written against -- not a config value, so it is a constant
here rather than something read from config.yaml.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.database.models import PostimapInfo

SUPPORTED_CONTRACT_VERSION = 2

# Account deletion (DELETE FROM accounts, cascading to everything hanging off
# it) is granted from this PostIMAP service version onward -- contract_version
# itself stays 1, since granting a new permission breaks nothing a consumer
# already does. Gate the capability on service_version, not contract_version.
MIN_ACCOUNT_DELETE_SERVICE_VERSION = (1, 0, 1)

# Folder creation (INSERT INTO folders) and deletion (UPDATE folders SET
# deleted_at) are granted from this PostIMAP service version onward.
MIN_FOLDER_CRUD_SERVICE_VERSION = (1, 3, 0)

# outbox.replaces_message_id -- editing or sending a draft without leaving a
# duplicate behind -- is granted, and the column exists at all, from this
# PostIMAP service version onward.
MIN_DRAFT_EDIT_SERVICE_VERSION = (1, 4, 0)

# sync_notifications -- the durable, acknowledgeable record of a write that
# never reached the server -- exists, and is granted, from this PostIMAP
# service version onward. Shipped in the same release as folder CRUD.
MIN_SYNC_NOTIFICATIONS_SERVICE_VERSION = (1, 3, 0)

# dav_accounts/dav_collections/dav_objects/dav_notifications -- CalDAV and
# CardDAV mirrored the same way mailboxes are -- exist, and are granted,
# from this PostIMAP service version onward. contract_version itself stays
# 1: every table and grant is new, so nothing an existing consumer already
# does can break.
MIN_DAV_SERVICE_VERSION = (1, 6, 0)

# outbox_attachments.content_id -- an attachment embedded inline, addressed
# from body_html by cid:<content_id>, rather than offered as a plain
# download -- exists, and is granted, from this PostIMAP service version
# onward. The column simply does not exist before it; inserting it against
# an older PostIMAP fails with a raw "column does not exist" error rather
# than a permission error, so this is checked before the insert is even
# attempted, not just before a stricter grant.
MIN_INLINE_ATTACHMENT_SERVICE_VERSION = (1, 7, 0)

# outbox.raw_source/target_folder_id/flags/internal_date, and kind="append"
# -- an APPEND of exact bytes into a chosen folder, with none of the
# recomposition kind="send"/"draft" do -- exist, and are granted, from this
# PostIMAP service version onward. The glacier's restore mechanism
# (glacier/restore.py) is the only thing that uses this.
#
# 🚨 Must stay above whatever PostIMAP version is actually shipping this
# capability -- the currently pinned test image is 1.10.0 and does not
# have it (tests/setup/images.py), so this cannot be set to anything at
# or below that without the gate silently reporting the capability
# available against a PostIMAP that does not actually have the columns.
# Set this to the exact version the outbox-append change ships under
# once that is known.
MIN_MESSAGE_APPEND_SERVICE_VERSION = (1, 11, 0)

# accounts.imap_user is updatable -- insert-only before this PostIMAP service
# version, so an older one refuses the write with a permission error.
# imap_host and imap_port stay insert-only.
MIN_IMAP_USER_UPDATE_SERVICE_VERSION = (1, 12, 0)

# sign_in_probes -- testing IMAP, SMTP and DAV credentials without creating
# an account -- exists, and is granted, from this PostIMAP service version
# onward. contract_version stays 1: a new table and a new channel change
# nothing an existing consumer does.
MIN_SIGN_IN_PROBE_SERVICE_VERSION = (1, 13, 0)


class ContractMismatchError(Exception):
    """Raised when the running PostIMAP's contract_version does not match."""


@dataclass(frozen=True)
class PostimapVersionInfo:
    """The versions reported by PostIMAP's postimap_info table."""

    contract_version: int
    service_version: str


async def read_postimap_info(session: AsyncSession) -> PostimapVersionInfo | None:
    """
    Read the single-row postimap_info table.

    Args:
        session: An open AsyncSession

    Returns:
        PostimapVersionInfo, or None if the row does not exist yet (PostIMAP
        has not finished its own migrations)
    """
    result = await session.execute(select(PostimapInfo).limit(1))
    row = result.scalar_one_or_none()
    if row is None:
        return None
    return PostimapVersionInfo(
        contract_version=row.contract_version,
        service_version=row.service_version,
    )


def assert_contract_version(info: PostimapVersionInfo) -> None:
    """
    Assert that PostIMAP's contract version matches what this build expects.

    A mismatch is fatal, not a degrade-and-continue: the write shapes this
    build relies on (nullable imap_uid, expunged_at, thread_id, outbox, ...)
    are guaranteed only for SUPPORTED_CONTRACT_VERSION.

    Args:
        info: Version info read from postimap_info

    Raises:
        ContractMismatchError: If contract_version does not match
    """
    if info.contract_version != SUPPORTED_CONTRACT_VERSION:
        raise ContractMismatchError(
            f"PostIMAP reports contract_version={info.contract_version} "
            f"(service_version={info.service_version}), but this build was "
            f"written against contract_version={SUPPORTED_CONTRACT_VERSION}. "
            f"Refusing to start against an incompatible contract."
        )


def _parse_service_version(service_version: str) -> tuple[int, ...]:
    """
    Parse a dotted X.Y.Z service version into a comparable tuple.

    A preview (X.Y.Z-rc.N) carries everything the release it precedes does, so it counts as X.Y.Z.

    Args:
        service_version: e.g. "1.0.1" or "2.0.0-rc.1"

    Returns:
        A tuple of ints, or an empty tuple if unparseable (treated as older
        than any real release -- a capability check against it correctly
        reports the capability as unavailable rather than raising)
    """
    parts: list[int] = []
    for piece in service_version.partition("-")[0].split("."):
        if not piece.isdigit():
            return ()
        parts.append(int(piece))
    return tuple(parts)


def supports_account_delete(info: PostimapVersionInfo) -> bool:
    """
    Whether the running PostIMAP grants DELETE on accounts.

    Args:
        info: Version info read from postimap_info

    Returns:
        True if service_version >= MIN_ACCOUNT_DELETE_SERVICE_VERSION
    """
    return _parse_service_version(info.service_version) >= MIN_ACCOUNT_DELETE_SERVICE_VERSION


def supports_folder_crud(info: PostimapVersionInfo) -> bool:
    """
    Whether the running PostIMAP grants folder creation and deletion.

    Args:
        info: Version info read from postimap_info

    Returns:
        True if service_version >= MIN_FOLDER_CRUD_SERVICE_VERSION
    """
    return _parse_service_version(info.service_version) >= MIN_FOLDER_CRUD_SERVICE_VERSION


def supports_draft_edit(info: PostimapVersionInfo) -> bool:
    """
    Whether the running PostIMAP has outbox.replaces_message_id.

    Args:
        info: Version info read from postimap_info

    Returns:
        True if service_version >= MIN_DRAFT_EDIT_SERVICE_VERSION
    """
    return _parse_service_version(info.service_version) >= MIN_DRAFT_EDIT_SERVICE_VERSION


def supports_sync_notifications(info: PostimapVersionInfo) -> bool:
    """
    Whether the running PostIMAP has the sync_notifications table and grants.

    Args:
        info: Version info read from postimap_info

    Returns:
        True if service_version >= MIN_SYNC_NOTIFICATIONS_SERVICE_VERSION
    """
    return (
        _parse_service_version(info.service_version)
        >= MIN_SYNC_NOTIFICATIONS_SERVICE_VERSION
    )


def supports_dav(info: PostimapVersionInfo) -> bool:
    """
    Whether the running PostIMAP mirrors calendars and contacts (the
    dav_accounts/dav_collections/dav_objects/dav_notifications tables and
    their grants).

    Args:
        info: Version info read from postimap_info

    Returns:
        True if service_version >= MIN_DAV_SERVICE_VERSION
    """
    return _parse_service_version(info.service_version) >= MIN_DAV_SERVICE_VERSION


def supports_inline_attachments(info: PostimapVersionInfo) -> bool:
    """
    Whether the running PostIMAP has outbox_attachments.content_id.

    Args:
        info: Version info read from postimap_info

    Returns:
        True if service_version >= MIN_INLINE_ATTACHMENT_SERVICE_VERSION
    """
    return (
        _parse_service_version(info.service_version) >= MIN_INLINE_ATTACHMENT_SERVICE_VERSION
    )


def supports_message_append(info: PostimapVersionInfo) -> bool:
    """
    Whether the running PostIMAP grants outbox kind="append" -- an APPEND
    of exact bytes into a chosen folder. The glacier's restore mechanism
    needs this, and moving a message into the glacier at all is gated on
    it too (restore must work before removal is offered).

    Args:
        info: Version info read from postimap_info

    Returns:
        True if service_version >= MIN_MESSAGE_APPEND_SERVICE_VERSION
    """
    return _parse_service_version(info.service_version) >= MIN_MESSAGE_APPEND_SERVICE_VERSION


def supports_imap_user_update(info: PostimapVersionInfo) -> bool:
    """
    Whether the running PostIMAP grants UPDATE on accounts.imap_user.

    Args:
        info: Version info read from postimap_info

    Returns:
        True if service_version >= MIN_IMAP_USER_UPDATE_SERVICE_VERSION
    """
    return (
        _parse_service_version(info.service_version) >= MIN_IMAP_USER_UPDATE_SERVICE_VERSION
    )


def supports_sign_in_probe(info: PostimapVersionInfo) -> bool:
    """
    Whether the running PostIMAP has the sign_in_probes table and grants.

    Args:
        info: Version info read from postimap_info

    Returns:
        True if service_version >= MIN_SIGN_IN_PROBE_SERVICE_VERSION
    """
    return _parse_service_version(info.service_version) >= MIN_SIGN_IN_PROBE_SERVICE_VERSION

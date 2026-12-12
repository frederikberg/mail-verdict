"""
A folder's role -- what it is for its account -- and which folder each
button files into.

The server flags roles (`folders.special_use`, read-only); MailVerdict keeps
an explicit one per folder (`folder_prefs.special_use_override`). The
effective role is the explicit one, else the server's flag; the explicit
value `none` takes the server's role away. Every query that asks what a
folder is reads it through `effective_role()`, `EFFECTIVE_ROLE_SQL` or
`effective_role_of()`, and every write of a role goes through
`set_folder_role`, which keeps each role on one folder per account.

`role_folder` is the one answer to "which folder is this account's X":
an explicit role beats a server flag, which beats a well-known name, and a
tie goes to the oldest folder. `archive_target` is what the Archive action
files into: the archive folder, else the folder holding everything (Gmail's
All Mail), which nothing else treats as the archive.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import case, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from mail_verdict.database.models import Folder, FolderPrefs

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

ROLES: tuple[str, ...] = ("inbox", "sent", "drafts", "archive", "junk", "trash", "all", "flagged")
NO_ROLE = "none"

# The roles an account's buttons and filing resolve to a single folder.
BUTTON_ROLES: tuple[str, ...] = ("inbox", "sent", "drafts", "archive", "junk", "trash", "all")

# Expects `folders` aliased `f` and `folder_prefs` aliased `fp` (outer join).
# NULL for a folder without a role.
EFFECTIVE_ROLE_SQL = f"nullif(coalesce(fp.special_use_override, f.special_use), '{NO_ROLE}')"

# Candidate last path segments for a role, tried by case-insensitive match
# among folders that carry no role at all, when no folder has the role.
# Archive is the role this matters for in practice -- RFC 6154's \Archive is
# optional and many real servers never send it, unlike \Trash and \Junk.
_ROLE_NAME_FALLBACKS: dict[str, tuple[str, ...]] = {
    "archive": ("archive", "archives"),
    "trash": ("trash", "deleted items", "deleted messages"),
    "junk": ("junk", "spam", "junk e-mail", "bulk mail"),
    "inbox": ("inbox",),
}


class RoleRefused(ValueError):
    """A role change that would leave the account without its inbox, or
    names no known role."""


@dataclass(frozen=True)
class RoleChange:
    """One folder whose explicit role a `set_folder_role` call changed.

    Attributes:
        folder_id: The folder
        before: Its explicit role before the call (None: none was set)
        after: Its explicit role after the call
    """

    folder_id: uuid.UUID
    before: str | None
    after: str | None


def effective_role() -> Any:
    """A folder's effective role as a select expression; the query joins
    `FolderPrefs` onto `Folder` with an outer join."""
    return func.nullif(func.coalesce(FolderPrefs.special_use_override, Folder.special_use), NO_ROLE)


def effective_role_of(server_role: str | None, override: str | None) -> str | None:
    """A folder's effective role from its server flag and explicit role."""
    role = override or server_role
    return None if role == NO_ROLE else role


async def role_folder(session: AsyncSession, account_id: uuid.UUID, role: str) -> uuid.UUID | None:
    """
    The account's folder for `role`: one with the role set explicitly, else
    one the server flags (and nobody overrode), else a folder without any
    role whose name is a well-known one for it. Ties go to the oldest
    folder, so the answer does not change between calls.

    Args:
        session: Database session
        account_id: Account to look in
        role: A role of ROLES

    Returns:
        The folder's id, or None
    """
    explicit = FolderPrefs.special_use_override == role
    flagged = FolderPrefs.special_use_override.is_(None) & (Folder.special_use == role)
    found = await session.scalar(
        select(Folder.id)
        .outerjoin(FolderPrefs, Folder.id == FolderPrefs.folder_id)
        .where(Folder.account_id == account_id, Folder.deleted_at.is_(None), or_(explicit, flagged))
        .order_by(case((explicit, 0), else_=1), Folder.created_at, Folder.id)
        .limit(1)
    )
    if found is not None:
        return found

    names = _ROLE_NAME_FALLBACKS.get(role)
    if not names:
        return None
    # imap_name is the full IMAP path, so a namespaced mailbox (INBOX.Archive
    # on a Dovecot with an INBOX namespace, INBOX/Archive elsewhere) is
    # matched by its last segment. The tuple's order decides between two
    # matches (Junk before Spam), then age.
    last_segment = func.regexp_replace(func.lower(Folder.imap_name), r"^.*[./]", "")
    priority = case(*[(last_segment == name, i) for i, name in enumerate(names)], else_=len(names))
    return await session.scalar(
        select(Folder.id)
        .outerjoin(FolderPrefs, Folder.id == FolderPrefs.folder_id)
        .where(
            Folder.account_id == account_id,
            Folder.deleted_at.is_(None),
            Folder.special_use.is_(None),
            FolderPrefs.special_use_override.is_(None),
            last_segment.in_(names),
        )
        .order_by(priority, Folder.created_at, Folder.id)
        .limit(1)
    )


async def archive_target(session: AsyncSession, account_id: uuid.UUID) -> uuid.UUID | None:
    """The folder the Archive action files into: the archive folder, else
    the folder holding every mail of the account (Gmail's All Mail)."""
    return await role_folder(session, account_id, "archive") or await role_folder(
        session, account_id, "all",
    )


async def account_roles(
    session: AsyncSession, account_id: uuid.UUID,
) -> dict[str, uuid.UUID | None]:
    """The folder each role of BUTTON_ROLES resolves to on this account."""
    return {role: await role_folder(session, account_id, role) for role in BUTTON_ROLES}


async def set_folder_role(
    session: AsyncSession, folder_id: uuid.UUID, role: str | None,
) -> list[RoleChange]:
    """
    Give a folder a role, and take that role from every other folder of
    its account, in the caller's transaction.

    `role` is one of ROLES; NO_ROLE takes the folder's role away, server
    flag included; None hands it back to the server's flag. Another folder
    losing the role gets NO_ROLE where the server flags it so, and its
    explicit role cleared otherwise.

    Args:
        session: Database session; the caller commits
        folder_id: A live folder
        role: The role, NO_ROLE, or None

    Returns:
        The explicit role of every folder touched, before and after, for
        an undo (`restore_roles`)

    Raises:
        RoleRefused: `role` is unknown, or INBOX would lose the inbox role
        LookupError: The folder does not exist
    """
    if role is not None and role != NO_ROLE and role not in ROLES:
        raise RoleRefused(f"Unknown role {role!r}; one of {', '.join(ROLES)} or {NO_ROLE}")
    target = (
        await session.execute(
            select(Folder.account_id, Folder.imap_name, Folder.special_use).where(
                Folder.id == folder_id, Folder.deleted_at.is_(None),
            )
        )
    ).one_or_none()
    if target is None:
        raise LookupError(str(folder_id))
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext('folder_roles'), hashtext(:account))"),
        {"account": str(target.account_id)},
    )
    rows = (
        await session.execute(
            select(
                Folder.id, Folder.imap_name, Folder.special_use, FolderPrefs.special_use_override,
            )
            .outerjoin(FolderPrefs, Folder.id == FolderPrefs.folder_id)
            .where(Folder.account_id == target.account_id, Folder.deleted_at.is_(None))
        )
    ).all()

    wanted: dict[uuid.UUID, str | None] = {folder_id: role}
    resulting = effective_role_of(target.special_use, role)
    if resulting is not None:
        for row in rows:
            holds = effective_role_of(row.special_use, row.special_use_override) == resulting
            if row.id != folder_id and holds:
                wanted[row.id] = NO_ROLE if row.special_use == resulting else None

    for row in rows:
        if row.imap_name.upper() != "INBOX" or row.id not in wanted:
            continue
        if effective_role_of(row.special_use, wanted[row.id]) != "inbox":
            raise RoleRefused("INBOX is always the inbox")

    changes: list[RoleChange] = []
    current = {row.id: row.special_use_override for row in rows}
    for changed_id, after in wanted.items():
        before = current.get(changed_id)
        if before == after:
            continue
        await _write_override(session, changed_id, after)
        changes.append(RoleChange(changed_id, before, after))
    return changes


async def restore_roles(session: AsyncSession, changes: list[RoleChange]) -> None:
    """Put back the explicit roles a `set_folder_role` call replaced, in the
    caller's transaction."""
    for change in changes:
        await _write_override(session, change.folder_id, change.before)


async def _write_override(session: AsyncSession, folder_id: uuid.UUID, value: str | None) -> None:
    await session.execute(
        pg_insert(FolderPrefs)
        .values(folder_id=folder_id, special_use_override=value)
        .on_conflict_do_update(index_elements=["folder_id"], set_={"special_use_override": value})
    )

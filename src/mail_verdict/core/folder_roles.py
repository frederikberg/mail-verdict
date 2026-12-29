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

import re
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import case, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from mail_verdict.database.models import Folder, FolderPrefs
from mail_verdict.database.owner import owner_of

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
    # Only a top-level folder, or one directly under INBOX on a server that
    # nests everything there (INBOX.Archive, INBOX/Archive), is found by its
    # name: "Projects/Archive" is somebody's own folder, and on a server of
    # labels a role reaching it would mark read or sweep mail that also
    # sits in the inbox. The tuple's order decides between two matches
    # (Junk before Spam), then age.
    without_role = await session.execute(
        select(Folder.id, Folder.imap_name)
        .outerjoin(FolderPrefs, Folder.id == FolderPrefs.folder_id)
        .where(
            Folder.account_id == account_id,
            Folder.deleted_at.is_(None),
            Folder.special_use.is_(None),
            FolderPrefs.special_use_override.is_(None),
        )
        .order_by(Folder.created_at, Folder.id)
    )
    matches = [
        (names.index(top_level), folder_id) for folder_id, imap_name in without_role.all()
        if (top_level := re.sub(r"^inbox[./]", "", imap_name.lower())) in names
    ]
    return min(matches, key=lambda match: match[0])[1] if matches else None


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
    flag included; None hands it back to the server's flag. A folder losing
    a role falls back to its server's flag only where no other folder holds
    that role; otherwise it gets NO_ROLE.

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
    account_id = await session.scalar(
        select(Folder.account_id).where(Folder.id == folder_id, Folder.deleted_at.is_(None))
    )
    if account_id is None:
        raise LookupError(str(folder_id))
    return await _settle(session, account_id, {folder_id: role}, keep=folder_id)


async def restore_roles(session: AsyncSession, changes: list[RoleChange]) -> None:
    """
    Put back the explicit roles a `set_folder_role` call replaced, in the
    caller's transaction, under the same one-folder-per-role rule: the
    folder the call was about gets its role back first.

    Raises:
        RoleRefused: Putting them back would take the inbox role from INBOX
    """
    if not changes:
        return
    account_id = await session.scalar(
        select(Folder.account_id).where(Folder.id == changes[0].folder_id)
    )
    if account_id is not None:
        await _settle(
            session, account_id, {c.folder_id: c.before for c in changes},
            keep=changes[0].folder_id,
        )


@dataclass(frozen=True)
class _Row:
    id: uuid.UUID
    imap_name: str
    server: str | None
    override: str | None
    created_at: Any


async def _settle(
    session: AsyncSession, account_id: uuid.UUID, wanted: dict[uuid.UUID, str | None], *,
    keep: uuid.UUID,
) -> list[RoleChange]:
    """Write `wanted` explicit roles, then make every role one folder's:
    `keep` wins a role it holds, else an explicit role, else the oldest."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext('folder_roles'), hashtext(:account))"),
        {"account": str(account_id)},
    )
    rows = [
        _Row(*row) for row in (
            await session.execute(
                select(
                    Folder.id, Folder.imap_name, Folder.special_use,
                    FolderPrefs.special_use_override, Folder.created_at,
                )
                .outerjoin(FolderPrefs, Folder.id == FolderPrefs.folder_id)
                .where(Folder.account_id == account_id, Folder.deleted_at.is_(None))
            )
        ).all()
    ]
    current = {row.id: row.override for row in rows}
    overrides = {row.id: wanted.get(row.id, row.override) for row in rows}

    def role_of(row: _Row) -> str | None:
        return effective_role_of(row.server, overrides[row.id])

    for _round in range(len(rows) + 1):
        holders: dict[str, list[_Row]] = {}
        for row in rows:
            if (held := role_of(row)) is not None:
                holders.setdefault(held, []).append(row)
        clash = next(((r, h) for r, h in holders.items() if len(h) > 1), None)
        if clash is None:
            break
        held, rivals = clash
        winner = min(rivals, key=lambda r: (
            r.id != keep, overrides[r.id] != held, r.created_at, r.id,
        ))
        for loser in rivals:
            if loser is winner:
                continue
            fallback = loser.server
            taken = fallback is not None and any(
                r is not loser and role_of(r) == fallback for r in rows
            )
            overrides[loser.id] = NO_ROLE if fallback == held or taken else None

    for row in rows:
        was_inbox = effective_role_of(row.server, current[row.id]) == "inbox"
        if row.imap_name.upper() == "INBOX" and was_inbox and role_of(row) != "inbox":
            raise RoleRefused("INBOX is always the inbox")

    changes: list[RoleChange] = []
    for row in rows:
        before, after = current[row.id], overrides[row.id]
        if before != after:
            await _write_override(session, account_id, row.id, after)
            changes.append(RoleChange(row.id, before, after))
    changes.sort(key=lambda c: c.folder_id != keep)
    return changes


async def _write_override(
    session: AsyncSession, account_id: uuid.UUID, folder_id: uuid.UUID, value: str | None,
) -> None:
    await session.execute(
        pg_insert(FolderPrefs)
        .values(
            folder_id=folder_id, account_id=account_id, user_id=owner_of(account_id),
            special_use_override=value,
        )
        .on_conflict_do_update(index_elements=["folder_id"], set_={"special_use_override": value})
    )

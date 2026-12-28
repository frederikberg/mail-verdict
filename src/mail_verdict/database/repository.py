"""
Repository layer for database operations.

All queries are account_id scoped for multi-account isolation.
PostIMAP owns message ingestion — MailVerdict reads/queries messages
and manages its own tables (verdicts, tags, prefs, settings).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Sequence
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from sqlalchemy import (
    ColumnElement,
    Text,
    and_,
    case,
    cast,
    delete,
    desc,
    false,
    func,
    not_,
    or_,
    select,
    true,
    union,
    union_all,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, defer

from mail_verdict.alerts.audience import account_owner_of, alert_visible_to
from mail_verdict.auth.scope import ADMIN_RING_KEY, Scope, admin_user_ids
from mail_verdict.core.cursor import after_tier_cursor
from mail_verdict.database.fuzzy import (
    fuzzy_token_predicate,
    ilike_escape,
    resolve_lexemes,
    set_word_similarity_threshold,
)
from mail_verdict.database.models import (
    Account,
    AccountPrefs,
    Alert,
    Attachment,
    Folder,
    FolderPrefs,
    GlacierAttachment,
    GlacierMessage,
    MailTag,
    Message,
    PushSubscription,
    SyncNotification,
    TagSource,
    Verdict,
    VerdictSource,
)
from mail_verdict.database.msg_key import compute_msg_key
from mail_verdict.database.projection import DISPLAY_COLUMNS, MessageDisplay
from mail_verdict.glacier.rows import glacier_as_message_select, touches_glacier
from mail_verdict.push.channels import channel_for_kind

if TYPE_CHECKING:
    from mail_verdict.database.connection import DatabaseConnection

class AccountRepository:
    """Repository for Account queries."""

    def __init__(self, db: DatabaseConnection) -> None:
        """
        Initialize repository with database connection.

        Args:
            db: Database connection instance
        """
        self._db = db

    async def get_by_id(self, account_id: uuid.UUID) -> Account | None:
        """
        Get an account by ID.

        Args:
            account_id: Account UUID

        Returns:
            Account if found, None otherwise
        """
        async with self._db.session() as session:
            result = await session.execute(
                select(Account).where(Account.id == account_id)
            )
            return result.scalar_one_or_none()

    async def get_all(self) -> list[Account]:
        """
        Get all accounts.

        Returns:
            List of all Account objects
        """
        async with self._db.session() as session:
            result = await session.execute(select(Account))
            return list(result.scalars().all())


class AccountPrefsRepository:
    """Repository for AccountPrefs CRUD operations."""

    def __init__(self, db: DatabaseConnection) -> None:
        """
        Initialize repository with database connection.

        Args:
            db: Database connection instance
        """
        self._db = db

    async def get_or_create(self, account_id: uuid.UUID) -> AccountPrefs:
        """
        Get existing prefs or create defaults for an account.

        Args:
            account_id: Account UUID

        Returns:
            AccountPrefs for the account
        """
        async with self._db.session() as session:
            result = await session.execute(
                select(AccountPrefs).where(
                    AccountPrefs.account_id == account_id,
                )
            )
            prefs = result.scalar_one_or_none()
            if prefs is not None:
                return prefs

            prefs = AccountPrefs(account_id=account_id)
            session.add(prefs)
            await session.flush()
            await session.refresh(prefs)
            return prefs

    async def update(
        self,
        account_id: uuid.UUID,
        **kwargs: Any,
    ) -> AccountPrefs:
        """
        Update account prefs fields.

        Creates the prefs row if it doesn't exist yet.

        Args:
            account_id: Account UUID
            **kwargs: Fields to update (emoji, spam_enabled, folder_order)

        Returns:
            Updated AccountPrefs
        """
        async with self._db.session() as session:
            # Upsert: insert defaults then update on conflict
            stmt = (
                pg_insert(AccountPrefs)
                .values(account_id=account_id, **kwargs)
                .on_conflict_do_update(
                    index_elements=["account_id"],
                    set_=kwargs,
                )
                .returning(AccountPrefs)
            )
            result = await session.execute(stmt)
            return result.scalar_one()

    async def get_by_account(self, account_id: uuid.UUID) -> AccountPrefs | None:
        """
        Get prefs for an account (without auto-creation).

        Args:
            account_id: Account UUID

        Returns:
            AccountPrefs if exists, None otherwise
        """
        async with self._db.session() as session:
            result = await session.execute(
                select(AccountPrefs).where(
                    AccountPrefs.account_id == account_id,
                )
            )
            return result.scalar_one_or_none()


class FolderPrefsRepository:
    """Repository for FolderPrefs CRUD operations."""

    def __init__(self, db: DatabaseConnection) -> None:
        """
        Initialize repository with database connection.

        Args:
            db: Database connection instance
        """
        self._db = db

    async def get_or_create(self, folder_id: uuid.UUID) -> FolderPrefs:
        """
        Get existing prefs or create defaults for a folder.

        Args:
            folder_id: Folder UUID

        Returns:
            FolderPrefs for the folder
        """
        async with self._db.session() as session:
            result = await session.execute(
                select(FolderPrefs).where(
                    FolderPrefs.folder_id == folder_id,
                )
            )
            prefs = result.scalar_one_or_none()
            if prefs is not None:
                return prefs

            prefs = FolderPrefs(folder_id=folder_id)
            session.add(prefs)
            await session.flush()
            await session.refresh(prefs)
            return prefs

    async def update(
        self,
        folder_id: uuid.UUID,
        **kwargs: Any,
    ) -> FolderPrefs:
        """
        Update folder prefs fields.

        Creates the prefs row if it doesn't exist yet.

        Args:
            folder_id: Folder UUID
            **kwargs: Fields to update (is_visible, display_name,
                      special_use_override)

        Returns:
            Updated FolderPrefs
        """
        async with self._db.session() as session:
            stmt = (
                pg_insert(FolderPrefs)
                .values(folder_id=folder_id, **kwargs)
                .on_conflict_do_update(
                    index_elements=["folder_id"],
                    set_=kwargs,
                )
                .returning(FolderPrefs)
            )
            result = await session.execute(stmt)
            return result.scalar_one()

    async def get_by_folder(self, folder_id: uuid.UUID) -> FolderPrefs | None:
        """
        Get prefs for a folder (without auto-creation).

        Args:
            folder_id: Folder UUID

        Returns:
            FolderPrefs if exists, None otherwise
        """
        async with self._db.session() as session:
            result = await session.execute(
                select(FolderPrefs).where(
                    FolderPrefs.folder_id == folder_id,
                )
            )
            return result.scalar_one_or_none()

    async def get_by_account(self, account_id: uuid.UUID) -> list[FolderPrefs]:
        """
        Get all folder prefs for an account's folders.

        Args:
            account_id: Account UUID

        Returns:
            List of FolderPrefs for all folders belonging to the account
        """
        async with self._db.session() as session:
            result = await session.execute(
                select(FolderPrefs)
                .join(Folder, FolderPrefs.folder_id == Folder.id)
                .where(Folder.account_id == account_id)
            )
            return list(result.scalars().all())


# The four scopeable parts of a search-page query. "to" matches to_addrs as
# a whole -- each element is already a "Name <addr>" string (see from_addr),
# so casting the JSONB array to text and matching against that finds a hit
# in either the name or the address of any recipient, without unnesting.
SEARCH_FIELDS = frozenset({"subject", "from", "to", "body"})


def _tsquery_text(tokens: list[str], *, prefix: bool = True) -> str | None:
    """AND tsquery syntax over already-tokenized lexemes (every token
    required, `:*` unless prefix=False asks for the lexeme itself).
    None -- not an empty string -- for no lexemes at all (e.g. a query of
    pure punctuation), so `to_tsquery('simple', NULL)`, and therefore
    `search_vector @@ NULL`, is what "no results" resolves to: ordinary
    SQL NULL propagation rather than a special case a caller has to
    remember to check for.

    A lexeme carrying a single quote (the 'simple' config does not split
    a contraction) is escaped the same way tsquery's own quoted-lexeme
    syntax requires -- doubling it, the same rule SQL string literals
    use.
    """
    if not tokens:
        return None
    suffix = ":*" if prefix else ""
    return " & ".join(f"'{token.replace(chr(39), chr(39) * 2)}'{suffix}" for token in tokens)


def _field_predicate(msg: Any, tokens: list[str], fields: frozenset[str]) -> Any:
    """The exact field-scope restriction (every token must match at least
    one of the toggled fields), checked per column against the candidate
    set produced by _build_candidate_query -- never against one
    concatenated haystack, which would let a token spanning two fields'
    boundary match wrongly."""
    conditions = []
    for token in tokens:
        pattern = f"%{ilike_escape(token)}%"
        parts = []
        if "subject" in fields:
            parts.append(msg.subject.ilike(pattern))
        if "from" in fields:
            parts.append(msg.from_addr.ilike(pattern))
        if "to" in fields:
            parts.append(cast(msg.to_addrs, Text).ilike(pattern))
        if "body" in fields:
            parts.append(msg.body_text.ilike(pattern))
        conditions.append(or_(*parts))
    return and_(*conditions)


# How many field tiers _match_tier ranks a whole-word match across, and
# therefore what a prefix-only match is offset by. The trigram fallback
# sits one past everything the primary stage can produce.
_FIELD_TIERS = 4
FALLBACK_MATCH_TIER = _FIELD_TIERS * 2


def _match_tier(msg: Any, tokens: list[str]) -> Any:
    """How well a candidate matched, ranked on two things: whether the
    query words are words in this message at all, and then which field
    they landed in. Computed over the real columns rather than through
    ts_rank -- PostIMAP's search_vector carries no setweight labels, so
    ts_rank provably cannot tell a subject hit from a body hit (observed:
    it ranks a body-only newsletter above a subject match). A tier is
    also explainable to a person, which is the property the ranking
    actually needs.

    Recall matches a prefix, which is what makes a partial word find
    anything and what makes the search fast. Ranking must not inherit
    that: searching a short word otherwise buries it under every longer
    word beginning with it, newest first, because both land in the same
    tier. So a message whose own lexemes include every query word comes
    first, and one that merely starts a longer word with them follows --
    within each half, by field:

    0: every token in subject
    1: every token in subject or from_addr
    2: every token in subject, from_addr or to_addrs
    3: otherwise -- at least one token is a body-only match (the
       candidate set is subject|from|body plus an explicit to_addrs
       branch, so failing all three of the above can only mean body)
    4-7: the same four, for a candidate matched only as a prefix

    Whole-word matching reads search_vector, the tsvector PostIMAP
    already maintains over subject, from_addr and body_text, so it costs
    a lexeme lookup rather than parsing any text per row. An address is
    one lexeme in that vector -- `name@example.com` never yields `name`
    -- so a hit inside from_addr or to_addrs counts as whole on its own
    terms: an address is an identifier somebody is typing part of, and
    demoting it would rank a person's own mail below a stranger's.
    """

    def _hits(*cols: Any) -> Any:
        return and_(
            *[or_(*[col.ilike(f"%{ilike_escape(t)}%") for col in cols]) for t in tokens]
        )

    subject_tier = _hits(msg.subject)
    from_tier = _hits(msg.subject, msg.from_addr)
    to_tier = _hits(msg.subject, msg.from_addr, cast(msg.to_addrs, Text))
    field_tier = case((subject_tier, 0), (from_tier, 1), (to_tier, 2), else_=3)

    exact_text = _tsquery_text(tokens, prefix=False)
    whole_word = or_(
        msg.search_vector.op("@@")(func.to_tsquery("simple", exact_text)),
        _hits(msg.from_addr, cast(msg.to_addrs, Text)),
    )
    return field_tier + case((whole_word, 0), else_=_FIELD_TIERS)


# What a candidate row carries through the union of arms: the columns a
# result row shows, plus the two the match predicates and the tier read.
# Never the raw source, the HTML body or the headers -- a candidate set of
# hundreds of rows would otherwise drag them through the sort and the dedup.
_CANDIDATE_COLUMNS: tuple[str, ...] = (*DISPLAY_COLUMNS, "body_text", "search_vector")


def _candidate_select(table: Any, *, is_glacier: bool) -> Any:
    """One arm of the candidate union over messages or glacier_messages."""
    return select(
        *[table.__table__.c[name] for name in _CANDIDATE_COLUMNS],
        (true() if is_glacier else false()).label("is_glacier"),
    )


def _display(row: Any) -> MessageDisplay:
    """A candidate or result row as the display record."""
    return MessageDisplay(**{name: getattr(row, name) for name in (*DISPLAY_COLUMNS, "is_glacier")})


async def _build_candidate_query(
    session: AsyncSession,
    account_ids: Collection[uuid.UUID],
    tokens: list[str],
    folder_ids: Sequence[uuid.UUID] | None,
    fields: frozenset[str],
    *,
    received_after: datetime | None = None,
    received_before: datetime | None = None,
    is_seen: bool | None = None,
) -> tuple[Any, Any] | None:
    """The primary-recall candidate set: tsquery-matched rows (subject,
    from_addr and body_text -- what search_vector covers) UNIONed with an
    explicit to_addrs branch when 'to' is requested, and with a glacier
    branch (design section 4.4) whenever this search's own scope can
    reach one (glacier/rows.py:touches_glacier) -- glacier_messages.search_vector
    replicates PostIMAP's own generated-column expression verbatim
    (migration 0034_glacier), so ranking behaves identically whichever
    table a row came from. search_vector does not cover to_addrs at all,
    and folding the to_addrs check in as an OR instead of a UNION
    measured 44x slower (647ms vs 14.7ms) -- it defeats the GIN index and
    forces a full detoast of every row.

    Every arm of the union is wrapped in one subquery, whose columns a
    caller layers the per-field restriction and the tier computation on top
    of -- the same shape regardless of how many arms actually ran. The arms
    carry only _CANDIDATE_COLUMNS, not whole message rows.

    🚨 Every arm is collected into a list and unioned exactly once at the
    end. `Select.union()` returns a `CompoundSelect`, which has no
    `.union()` method of its own -- so chaining `candidate_stmt =
    candidate_stmt.union(...)` a second time (the "to" field arm plus a
    glacier arm, or two glacier arms) raised `AttributeError` the moment
    more than one extra arm applied, which is the default field set
    ("to" is on by default) as soon as any glacier exists.

    received_after/received_before narrow the candidate set itself (every
    arm of the union alike) rather than being applied to the page
    returned -- a message with no Date header (received_at IS NULL) never
    matches either bound, the same choice search's NULLS LAST ordering
    already makes for a dateless message: nothing to compare a range
    against, so it is excluded rather than assumed in or out of range.

    Returns:
        (subquery, its column collection), or None when the query has no
        lexemes at all -- nothing to build a candidate set from.
    """
    tsquery_text = _tsquery_text(tokens)
    if tsquery_text is None:
        return None
    primary = Message.search_vector.op("@@")(func.to_tsquery("simple", tsquery_text))

    base = _candidate_select(Message, is_glacier=False).where(
        Message.expunged_at.is_(None), Message.account_id.in_(account_ids),
    )
    if folder_ids is not None:
        base = base.where(Message.folder_id.in_(folder_ids))
    if received_after is not None:
        base = base.where(Message.received_at >= received_after)
    if received_before is not None:
        base = base.where(Message.received_at <= received_before)
    if is_seen is not None:
        base = base.where(Message.is_seen == is_seen)

    arms: list[Any] = [base.where(primary)]
    if "to" in fields:
        to_predicate = and_(
            *[cast(Message.to_addrs, Text).ilike(f"%{ilike_escape(t)}%") for t in tokens]
        )
        arms.append(base.where(to_predicate))

    glacier_folders = await touches_glacier(
        session, account_ids=account_ids, folder_ids=folder_ids,
    )
    if glacier_folders:
        glacier_primary = GlacierMessage.search_vector.op("@@")(
            func.to_tsquery("simple", tsquery_text)
        )
        glacier_base = _candidate_select(GlacierMessage, is_glacier=True).where(
            GlacierMessage.visible_at.is_not(None), GlacierMessage.folder_id.in_(glacier_folders),
        )
        if received_after is not None:
            glacier_base = glacier_base.where(GlacierMessage.received_at >= received_after)
        if received_before is not None:
            glacier_base = glacier_base.where(GlacierMessage.received_at <= received_before)
        if is_seen is not None:
            glacier_base = glacier_base.where(GlacierMessage.is_seen == is_seen)
        arms.append(glacier_base.where(glacier_primary))
        if "to" in fields:
            glacier_to_predicate = and_(
                *[
                    cast(GlacierMessage.to_addrs, Text).ilike(f"%{ilike_escape(t)}%")
                    for t in tokens
                ]
            )
            arms.append(glacier_base.where(glacier_to_predicate))

    candidate_stmt: Any = arms[0] if len(arms) == 1 else union(*arms)
    sub = candidate_stmt.subquery()
    return sub, sub.c


async def _bodies_of(session: AsyncSession, ids: list[uuid.UUID]) -> dict[uuid.UUID, str | None]:
    """body_text of the live or glaciered messages with these ids -- for the
    handful of rows on a result page, whose snippets are cut from it."""
    if not ids:
        return {}
    live = select(Message.id, Message.body_text).where(Message.id.in_(ids))
    glacier = select(GlacierMessage.id, GlacierMessage.body_text).where(
        GlacierMessage.id.in_(ids), GlacierMessage.visible_at.is_not(None),
    )
    rows = (await session.execute(union_all(live, glacier))).all()
    return {row.id: row.body_text for row in rows}


def _row_haystack(m: MessageDisplay, body_text: str | None, fields: frozenset[str]) -> str:
    """The same fields _field_predicate scoped to, concatenated for
    _build_snippet -- built from the fetched row and, when the body is
    searched, the body fetched for the page's rows alone."""
    parts: list[str] = []
    if "subject" in fields:
        parts.append(m.subject or "")
    if "from" in fields:
        parts.append(m.from_addr or "")
    if "to" in fields:
        parts.append(" ".join(m.to_addrs) if m.to_addrs else "")
    if "body" in fields:
        parts.append(body_text or "")
    return " ".join(parts)


def _build_snippet(haystack: str, tokens: list[str], window: int = 60) -> str | None:
    """A **bold**-marked excerpt centred on the first token found as a
    literal substring (case-insensitive) -- the same markers the UI's
    renderSnippet already expects. A row that matched purely on trigram
    similarity (no literal substring present anywhere) falls back to a
    plain leading excerpt, still useful context even unmarked."""
    lower = haystack.lower()
    for token in tokens:
        idx = lower.find(token.lower())
        if idx == -1:
            continue
        start = max(0, idx - window)
        end = min(len(haystack), idx + len(token) + window)
        prefix = "…" if start > 0 else ""
        suffix = "…" if end < len(haystack) else ""
        return (
            f"{prefix}{haystack[start:idx]}"
            f"**{haystack[idx : idx + len(token)]}**"
            f"{haystack[idx + len(token) : end]}{suffix}"
        )
    excerpt = haystack.strip()
    if not excerpt:
        return None
    return excerpt[:140] + "…" if len(excerpt) > 140 else excerpt


class MessageRepository:
    """
    Repository for Message read operations.

    All queries are scoped by account_id. PostIMAP handles message
    ingestion — this repository is read-only for messages.
    """

    def __init__(self, db: DatabaseConnection) -> None:
        """
        Initialize repository with database connection.

        Args:
            db: Database connection instance
        """
        self._db = db

    async def get_by_id(
        self,
        account_id: uuid.UUID,
        message_id: uuid.UUID,
    ) -> Message | None:
        """
        Get a single message by ID with account scoping.

        Args:
            account_id: Account scope
            message_id: Message UUID

        Returns:
            Message if found and owned by account, None otherwise
        """
        async with self._db.session() as session:
            result = await session.execute(
                select(Message).where(
                    Message.id == message_id,
                    Message.account_id == account_id,
                )
            )
            return result.scalar_one_or_none()

    async def get_by_folder(
        self,
        folder_id: uuid.UUID,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[Message]:
        """
        Get messages in a folder, newest first.

        Excludes expunged messages (expunged_at IS NOT NULL).

        Args:
            folder_id: Folder to list
            limit: Max results
            offset: Skip count

        Returns:
            Messages in the folder
        """
        async with self._db.session() as session:
            stmt = (
                select(Message)
                .where(
                    Message.folder_id == folder_id,
                    Message.expunged_at.is_(None),
                )
                .order_by(desc(Message.received_at))
                .limit(limit)
                .offset(offset)
            )
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def get_by_folder_and_uid(
        self,
        folder_id: uuid.UUID,
        imap_uid: int,
    ) -> Message | None:
        """
        Get a single message by folder and IMAP UID.

        Args:
            folder_id: Folder UUID
            imap_uid: IMAP UID within folder

        Returns:
            Message if found, None otherwise
        """
        async with self._db.session() as session:
            result = await session.execute(
                select(Message).where(
                    Message.folder_id == folder_id,
                    Message.imap_uid == imap_uid,
                )
            )
            return result.scalar_one_or_none()

    async def get_by_message_id(
        self,
        account_id: uuid.UUID,
        message_id: str,
    ) -> list[Message]:
        """
        Find messages by RFC 2822 Message-ID header.

        Args:
            account_id: Account scope
            message_id: RFC 2822 Message-ID header value

        Returns:
            Matching messages (may span folders)
        """
        async with self._db.session() as session:
            result = await session.execute(
                select(Message).where(
                    Message.account_id == account_id,
                    Message.message_id == message_id,
                )
            )
            return list(result.scalars().all())

    async def search_fulltext_with_snippet(
        self,
        account_ids: Collection[uuid.UUID],
        query: str,
        *,
        limit: int = 20,
    ) -> list[tuple[Message, str]]:
        """
        Full-text search returning a highlighted snippet per result.

        The snippet is built from the same coalesced subject/from/body text
        the generated search_vector column itself indexes on, so a
        truncated message with no body still gets a snippet from its
        subject/sender rather than an empty one.

        Args:
            account_ids: The accounts to search -- the caller's own, narrowed
                to the one it named (auth/scope.py's Scope.narrow); never
                "every account"
            query: Search query string
            limit: Max results

        Returns:
            (Message, snippet) pairs ranked by relevance
        """
        async with self._db.session() as session:
            ts_query = func.websearch_to_tsquery("simple", query)
            searchable_text = (
                func.coalesce(Message.subject, "")
                + " "
                + func.coalesce(Message.from_addr, "")
                + " "
                + func.coalesce(Message.body_text, "")
            )
            snippet = func.ts_headline(
                "simple", searchable_text, ts_query,
                "StartSel=**, StopSel=**, MaxWords=35, MinWords=15",
            )
            rank = func.ts_rank(Message.search_vector, ts_query)

            live_stmt = select(Message, snippet.label("snippet"), rank.label("rank")).where(
                Message.expunged_at.is_(None), Message.search_vector.op("@@")(ts_query),
                Message.account_id.in_(account_ids),
            )

            glacier_folders = await touches_glacier(
                session, account_ids=account_ids, folder_ids=None,
            )
            if not glacier_folders:
                stmt = live_stmt.order_by(desc(rank)).limit(limit)
                result = await session.execute(stmt)
                return [(row[0], row[1]) for row in result.all()]

            glacier_searchable_text = (
                func.coalesce(GlacierMessage.subject, "")
                + " "
                + func.coalesce(GlacierMessage.from_addr, "")
                + " "
                + func.coalesce(GlacierMessage.body_text, "")
            )
            glacier_snippet = func.ts_headline(
                "simple", glacier_searchable_text, ts_query,
                "StartSel=**, StopSel=**, MaxWords=35, MinWords=15",
            )
            glacier_rank = func.ts_rank(GlacierMessage.search_vector, ts_query)
            glacier_stmt = (
                glacier_as_message_select()
                .add_columns(glacier_snippet.label("snippet"), glacier_rank.label("rank"))
                .where(
                    GlacierMessage.search_vector.op("@@")(ts_query),
                    GlacierMessage.account_id.in_(account_ids),
                )
            )

            sub = live_stmt.union_all(glacier_stmt).subquery()
            entity = aliased(Message, sub)
            ranked = (
                select(entity, sub.c.snippet)
                .order_by(desc(sub.c.rank))
                .limit(limit)
            )
            result = await session.execute(ranked)
            return [(row[0], row[1]) for row in result.all()]

    async def tokenize(self, query: str) -> list[str]:
        """The distinct lexemes Postgres's 'simple' parser extracts from a
        raw search query -- computed once per request and threaded through
        search_messages, search_messages_fallback, resolve_search_cursor
        and count_search_candidates so every one of them agrees on what a
        "token" is. See resolve_lexemes for why this goes through
        Postgres rather than a Python-side split.
        """
        async with self._db.session() as session:
            return await resolve_lexemes(session, query)

    async def resolve_search_cursor(
        self, account_ids: Collection[uuid.UUID], message_id: uuid.UUID, tokens: list[str],
    ) -> tuple[datetime | None, uuid.UUID, int] | None:
        """
        (received_at, id, tier) for a keyset cursor row.

        Args:
            account_ids: The accounts the search covers; a cursor naming a
                message of any other account is invalid
            message_id: The cursor row (GET /api/search's `before`)
            tokens: This search's tokens, from tokenize()

        Returns:
            None if the message does not exist, or is not in one of the
            accounts (an invalid cursor)
        """
        async with self._db.session() as session:
            tier = _match_tier(Message, tokens)
            stmt = select(Message.received_at, Message.id, tier).where(
                Message.id == message_id, Message.account_id.in_(account_ids),
            )
            row = (await session.execute(stmt)).one_or_none()
            if row is not None:
                return (row[0], row[1], row[2])
            # A cursor pointing at a glaciered result -- the message
            # exists, just not in `messages` (design section 4.4).
            glacier_tier = _match_tier(GlacierMessage, tokens)
            glacier_stmt = select(
                GlacierMessage.received_at, GlacierMessage.id, glacier_tier,
            ).where(
                GlacierMessage.id == message_id, GlacierMessage.visible_at.is_not(None),
                GlacierMessage.account_id.in_(account_ids),
            )
            glacier_row = (await session.execute(glacier_stmt)).one_or_none()
            if glacier_row is None:
                return None
            return (glacier_row[0], glacier_row[1], glacier_row[2])

    async def count_search_candidates(
        self,
        account_ids: Collection[uuid.UUID],
        tokens: list[str],
        *,
        folder_ids: Sequence[uuid.UUID] | None = None,
        fields: frozenset[str] = SEARCH_FIELDS,
        received_after: datetime | None = None,
        received_before: datetime | None = None,
        is_seen: bool | None = None,
    ) -> int:
        """
        An exact count over the same candidate predicate search_messages
        pages through -- computed once, not by summing pages, so the
        number a person sees does not move as they scroll.

        Args:
            account_ids, tokens, folder_ids, fields: As in search_messages
            received_after, received_before, is_seen: As in search_messages

        Returns:
            0 when tokens has no lexemes at all
        """
        async with self._db.session() as session:
            built = await _build_candidate_query(
                session, account_ids, tokens, folder_ids, fields,
                received_after=received_after, received_before=received_before,
                is_seen=is_seen,
            )
            if built is None:
                return 0
            _sub, msg = built
            field_pred = _field_predicate(msg, tokens, fields)
            stmt = select(func.count(msg.id)).where(field_pred)
            return (await session.execute(stmt)).scalar_one()

    async def search_messages(
        self,
        account_ids: Collection[uuid.UUID],
        tokens: list[str],
        *,
        folder_ids: Sequence[uuid.UUID] | None = None,
        fields: frozenset[str] = SEARCH_FIELDS,
        received_after: datetime | None = None,
        received_before: datetime | None = None,
        is_seen: bool | None = None,
        cursor_received_at: datetime | None = None,
        cursor_id: uuid.UUID | None = None,
        cursor_tier: int | None = None,
        limit: int = 50,
    ) -> list[tuple[MessageDisplay, str | None, int]]:
        """
        Field- and folder-scoped search, ranked by field tier then newest
        first, keyset-paged.

        The recall stage is a prefix-AND tsquery over search_vector
        (subject, from_addr and body_text -- what PostIMAP's generated
        column indexes), not trigram similarity: a bare ILIKE over every
        body is already far cheaper than the trigram path this replaces,
        and the indexed tsquery path is thousands of times cheaper again.
        Every token is required, matched as a prefix so a partial word
        still finds a hit. Ranking is by explicit field tier (see
        _match_tier) rather than ts_rank, because search_vector carries
        no per-field weights and ts_rank provably cannot tell a subject
        hit from a body hit here.

        Unlike search_fulltext_with_snippet above (stemmed tsquery, ranked
        by relevance -- what the MCP search tool still uses), the 'simple'
        text search config applies no stemming at all, so a plural does
        not automatically match its singular -- deliberate, since once
        results are ranked by tier rather than by ts_rank, "matches" needs
        a single, predictable meaning.

        folder_ids is enforced here, in the query itself -- a caller
        filtering the returned page instead would silently turn a scoped
        search into an unscoped one with a smaller page, and would make
        keyset pagination lose rows across page boundaries. Same reason
        received_after/received_before narrow the candidate query rather
        than filtering the page.

        A query with no lexemes at all (tokens == []) returns no rows --
        the caller (GET /api/search) is expected to have already checked
        this via tokenize() before running search_messages_fallback or
        count_search_candidates, rather than each of them repeating it.

        Args:
            account_ids: The accounts to search -- the caller's own, narrowed
                to the one it named (auth/scope.py's Scope.narrow); never
                "every account"
            tokens: This search's tokens, from tokenize()
            folder_ids: Restrict to these folders, or None for no restriction
            fields: Which of "subject"/"from"/"to"/"body" to search
            received_after, received_before: Inclusive bounds on
                received_at; a message with no Date header matches
                neither and is excluded once either bound is given
            is_seen: Only read (True) or only unread (False) messages
            cursor_received_at, cursor_id, cursor_tier: Keyset cursor, from
                resolve_search_cursor
            limit: Max rows

        Returns:
            (display row, snippet, tier) triples ordered (tier ASC,
            received_at DESC NULLS LAST, id DESC). snippet is None only
            when the matched text was empty.
        """
        async with self._db.session() as session:
            built = await _build_candidate_query(
                session, account_ids, tokens, folder_ids, fields,
                received_after=received_after, received_before=received_before,
                is_seen=is_seen,
            )
            if built is None:
                return []
            _sub, msg = built

            field_pred = _field_predicate(msg, tokens, fields)
            tier = _match_tier(msg, tokens)

            stmt = (
                select(
                    *[msg[name] for name in DISPLAY_COLUMNS], msg.is_glacier,
                    tier.label("tier"),
                )
                .where(field_pred)
                .order_by(tier, desc(msg.received_at).nulls_last(), desc(msg.id))
            )
            if cursor_id is not None:
                stmt = stmt.where(
                    after_tier_cursor(
                        tier, msg.received_at, msg.id,
                        cursor_tier if cursor_tier is not None else 0,
                        cursor_received_at, cursor_id,
                    )
                )
            stmt = stmt.limit(limit)

            rows = (await session.execute(stmt)).all()
            bodies = (
                await _bodies_of(session, [row.id for row in rows]) if "body" in fields else {}
            )
            results = []
            for row in rows:
                shown = _display(row)
                haystack = _row_haystack(shown, bodies.get(row.id), fields)
                results.append((shown, _build_snippet(haystack, tokens), row.tier))
            return results

    async def search_messages_fallback(
        self,
        account_ids: Collection[uuid.UUID],
        tokens: list[str],
        *,
        folder_ids: Sequence[uuid.UUID] | None = None,
        received_after: datetime | None = None,
        received_before: datetime | None = None,
        is_seen: bool | None = None,
        limit: int = 50,
    ) -> list[tuple[MessageDisplay, str | None]]:
        """
        The trigram fallback tier: subject + from only, fired by the
        endpoint solely when search_messages' first page came back empty
        (and only for the first page -- a cursor never reaches this).
        Body is deliberately never trigram-matched here, which is the
        18-second-per-query cost the tsquery path above exists to avoid.
        Already newest-first with no tier of its own.

        Args:
            account_ids: As in search_messages
            tokens: This search's tokens, from tokenize()
            folder_ids: Restrict to these folders, or None for no restriction
            received_after, received_before, is_seen: As in search_messages
            limit: Max rows

        Returns:
            (Message, snippet) pairs, newest first. Empty when tokens is
            empty.
        """
        if not tokens:
            return []
        async with self._db.session() as session:
            # pg_trgm.word_similarity_threshold is a session GUC the %>
            # operator reads rather than an argument it takes -- SET
            # LOCAL scopes the 0.6 validated against real typos to this
            # transaction only. See fuzzy_token_predicate for why the
            # operator form is required at all. It applies to both arms
            # of the union below alike -- a session GUC, not a per-table
            # setting (design section 4.4).
            await set_word_similarity_threshold(session)

            base = select(
                *[Message.__table__.c[name] for name in DISPLAY_COLUMNS],
                false().label("is_glacier"),
            ).where(Message.expunged_at.is_(None), Message.account_id.in_(account_ids))
            if folder_ids is not None:
                base = base.where(Message.folder_id.in_(folder_ids))
            if received_after is not None:
                base = base.where(Message.received_at >= received_after)
            if received_before is not None:
                base = base.where(Message.received_at <= received_before)
            if is_seen is not None:
                base = base.where(Message.is_seen == is_seen)
            stmt: Any = base.where(
                *[fuzzy_token_predicate(t, (Message.subject, Message.from_addr)) for t in tokens]
            )

            glacier_folders = await touches_glacier(
                session, account_ids=account_ids, folder_ids=folder_ids,
            )
            ordered: Any = Message
            if glacier_folders:
                glacier_base = select(
                    *[GlacierMessage.__table__.c[name] for name in DISPLAY_COLUMNS],
                    true().label("is_glacier"),
                ).where(
                    GlacierMessage.visible_at.is_not(None),
                    GlacierMessage.folder_id.in_(glacier_folders),
                )
                if received_after is not None:
                    glacier_base = glacier_base.where(
                        GlacierMessage.received_at >= received_after
                    )
                if received_before is not None:
                    glacier_base = glacier_base.where(
                        GlacierMessage.received_at <= received_before
                    )
                if is_seen is not None:
                    glacier_base = glacier_base.where(GlacierMessage.is_seen == is_seen)
                glacier_stmt = glacier_base.where(
                    *[
                        fuzzy_token_predicate(
                            t, (GlacierMessage.subject, GlacierMessage.from_addr),
                        )
                        for t in tokens
                    ]
                )
                union_sub = stmt.union(glacier_stmt).subquery()
                ordered = union_sub.c
                stmt = select(union_sub)

            stmt = stmt.order_by(
                desc(ordered.received_at).nulls_last(), desc(ordered.id),
            ).limit(limit)
            result = await session.execute(stmt)
            return [
                (
                    _display(row),
                    _build_snippet(f"{row.subject or ''} {row.from_addr or ''}", tokens),
                )
                for row in result.all()
            ]


class VerdictRepository:
    """Repository for Verdict CRUD operations."""

    def __init__(self, db: DatabaseConnection) -> None:
        """
        Initialize repository with database connection.

        Args:
            db: Database connection instance
        """
        self._db = db

    async def create_verdict(
        self,
        mail_id: uuid.UUID,
        account_id: uuid.UUID,
        is_spam: bool,
        source: VerdictSource,
        *,
        message_id_hdr: str | None = None,
        model_used: str | None = None,
        reasoning: str | None = None,
    ) -> Verdict:
        """
        Create a new verdict for a message.

        msg_key and from_addr are derived here from the message row rather
        than accepted as parameters, so every call site gets the durability
        gate correctly populated without having to know how it's computed.

        Args:
            mail_id: Message this verdict applies to
            account_id: Account the message belongs to
            is_spam: Spam classification result
            source: How this verdict was produced
            message_id_hdr: RFC Message-ID header, copied at verdict time --
                the durability gate for source=ai keys on this, not on
                mail_id, since it must survive retention purge and resync
            model_used: AI model identifier
            reasoning: Explanation text

        Returns:
            Created Verdict
        """
        async with self._db.session() as session:
            result = await session.execute(
                select(
                    Message.message_id,
                    Message.from_addr,
                    Message.subject,
                    Message.received_at,
                    Message.size_bytes,
                ).where(Message.id == mail_id)
            )
            row = result.one_or_none()

            if row is None:
                # The message is already gone (expunged and purged) by the
                # time a verdict is recorded for it -- keep the key stable
                # rather than losing the row to a NOT NULL violation.
                msg_key = message_id_hdr or f"legacy:{mail_id}"
                from_addr = None
            else:
                msg_key = compute_msg_key(
                    account_id=account_id,
                    message_id_hdr=message_id_hdr or row.message_id,
                    from_addr=row.from_addr,
                    subject=row.subject,
                    received_at=row.received_at,
                    size_bytes=row.size_bytes,
                )
                from_addr = row.from_addr

            verdict = Verdict(
                mail_id=mail_id,
                account_id=account_id,
                message_id_hdr=message_id_hdr,
                msg_key=msg_key,
                from_addr=from_addr,
                from_hash=from_addr,
                is_spam=is_spam,
                source=source,
                model_used=model_used,
                reasoning=reasoning,
            )
            session.add(verdict)
            await session.flush()
            await session.refresh(verdict)
            return verdict

    async def get_latest_for_mail(self, mail_id: uuid.UUID) -> Verdict | None:
        """
        Get the most recent verdict for a message.

        Args:
            mail_id: Message UUID

        Returns:
            Latest Verdict or None
        """
        async with self._db.session() as session:
            result = await session.execute(
                select(Verdict)
                .where(Verdict.mail_id == mail_id)
                .order_by(desc(Verdict.created_at))
                .limit(1)
            )
            return result.scalar_one_or_none()

    async def has_ai_verdict_for_msg_key(
        self,
        account_id: uuid.UUID,
        msg_key: str,
        from_addr: str | None,
    ) -> bool:
        """
        Check whether an AI verdict already exists for this durable
        message identity -- the never-classify-twice gate. Keyed on
        msg_key rather than message_id_hdr so a message with no
        Message-ID header (msg_key's hash fallback) is covered too, and
        `from_addr` is included so a sender forging the Message-ID of a
        message already verdicted cannot bypass classification.

        Args:
            account_id: Account scope
            msg_key: The durable key (see database/msg_key.py)
            from_addr: Envelope sender, or None

        Returns:
            True if a source=ai verdict already exists for this identity
        """
        async with self._db.session() as session:
            result = await session.execute(
                select(Verdict.id)
                .where(
                    Verdict.account_id == account_id,
                    Verdict.msg_key == msg_key,
                    Verdict.source == VerdictSource.AI,
                    Verdict.from_addr == from_addr if from_addr else Verdict.from_addr.is_(None),
                )
                .limit(1)
            )
            return result.scalar_one_or_none() is not None

    async def get_current_verdict(self, mail_id: uuid.UUID) -> Verdict | None:
        """
        The verdict a caller should treat as current for a message: the
        latest user_feedback row if one exists, otherwise the latest
        ai/rule row. Never a naive "latest by created_at" across sources
        -- a user's correction must not be shadowed by a model call that
        was already in flight when they made it, however the two rows'
        timestamps happen to land (see pipeline/context.py's VerdictView,
        which this mirrors for the feedback listener's use).

        Args:
            mail_id: Message's current row id

        Returns:
            The current Verdict, or None if none has ever been recorded
        """
        async with self._db.session() as session:
            feedback_result = await session.execute(
                select(Verdict)
                .where(Verdict.mail_id == mail_id, Verdict.source == VerdictSource.USER_FEEDBACK)
                .order_by(desc(Verdict.created_at))
                .limit(1)
            )
            row = feedback_result.scalar_one_or_none()
            if row is not None:
                return row
            other_result = await session.execute(
                select(Verdict)
                .where(Verdict.mail_id == mail_id, Verdict.source != VerdictSource.USER_FEEDBACK)
                .order_by(desc(Verdict.created_at))
                .limit(1)
            )
            return other_result.scalar_one_or_none()

    async def get_stats(
        self,
        account_id: uuid.UUID,
    ) -> dict[str, int]:
        """
        Get verdict statistics for an account.

        Args:
            account_id: Account scope (joins through Message)

        Returns:
            Dict with keys: total, spam, ham
        """
        async with self._db.session() as session:
            stmt = (
                select(
                    func.count(Verdict.id).label("total"),
                    func.count(Verdict.id).filter(Verdict.is_spam.is_(True)).label("spam"),
                    func.count(Verdict.id).filter(Verdict.is_spam.is_(False)).label("ham"),
                )
                .join(Message, Verdict.mail_id == Message.id)
                .where(Message.account_id == account_id)
            )
            result = await session.execute(stmt)
            row = result.one()
            return {
                "total": row.total,
                "spam": row.spam,
                "ham": row.ham,
            }


class FolderRepository:
    """Repository for Folder read operations.

    PostIMAP handles folder creation and sync state updates.
    This repository provides read access and preference management.
    """

    def __init__(self, db: DatabaseConnection) -> None:
        """
        Initialize repository with database connection.

        Args:
            db: Database connection instance
        """
        self._db = db

    async def get_by_account(self, account_id: uuid.UUID) -> list[Folder]:
        """
        Get all folders for an account.

        Args:
            account_id: Account UUID

        Returns:
            List of Folder objects
        """
        async with self._db.session() as session:
            result = await session.execute(
                select(Folder).where(Folder.account_id == account_id)
            )
            return list(result.scalars().all())

    async def get_by_id(self, folder_id: uuid.UUID) -> Folder | None:
        """
        Get a folder by ID.

        Args:
            folder_id: Folder UUID

        Returns:
            Folder if found, None otherwise
        """
        async with self._db.session() as session:
            result = await session.execute(
                select(Folder).where(Folder.id == folder_id)
            )
            return result.scalar_one_or_none()

    async def get_by_imap_name(
        self,
        account_id: uuid.UUID,
        imap_name: str,
    ) -> Folder | None:
        """
        Get a folder by IMAP name within an account.

        Args:
            account_id: Account scope
            imap_name: IMAP folder path

        Returns:
            Folder if found, None otherwise
        """
        async with self._db.session() as session:
            result = await session.execute(
                select(Folder).where(
                    Folder.account_id == account_id,
                    Folder.imap_name == imap_name,
                )
            )
            return result.scalar_one_or_none()

    async def get_effective_special_use(self, folder_id: uuid.UUID) -> str | None:
        """
        Get a folder's effective role (core/folder_roles.py).

        Args:
            folder_id: Folder UUID

        Returns:
            Effective role, or None if it has none
        """
        from mail_verdict.core.folder_roles import effective_role

        async with self._db.session() as session:
            result = await session.execute(
                select(effective_role())
                .select_from(Folder)
                .outerjoin(FolderPrefs, Folder.id == FolderPrefs.folder_id)
                .where(Folder.id == folder_id)
            )
            return result.scalar_one_or_none()

    async def resolve_special_folder(
        self, account_id: uuid.UUID, role: str,
    ) -> uuid.UUID | None:
        """
        The account's folder for a role (core/folder_roles.py's role_folder).

        Args:
            account_id: Account to look up
            role: Folder role key (e.g., "archive", "junk", "trash", "inbox")

        Returns:
            Folder UUID or None
        """
        from mail_verdict.core.folder_roles import role_folder

        async with self._db.session() as session:
            return await role_folder(session, account_id, role)


class RowMarks(NamedTuple):
    """What a list row shows beside its sender and subject."""

    has_attachments: bool
    verdict_is_spam: bool | None


async def list_row_marks(
    session: AsyncSession, message_ids: Sequence[uuid.UUID],
) -> dict[uuid.UUID, RowMarks]:
    """
    The paperclip and spam marks for a page of list rows, in two reads
    for the whole page rather than two per row.

    has_attachments counts every attachment row, the same set the reading
    pane lists. verdict_is_spam is the latest verdict by created_at, the
    one the reading pane shows (VerdictRepository.get_latest_for_mail);
    None when the message has never been classified.

    Returns:
        A mark for every id given
    """
    ids = list(message_ids)
    if not ids:
        return {}
    attached = set(
        (
            await session.execute(
                select(Attachment.message_id).where(Attachment.message_id.in_(ids)).distinct()
            )
        ).scalars()
    )
    # A glaciered message's attachments live in glacier_attachments, keyed
    # by glacier_message_id -- a glacier row's own id never appears in
    # attachments at all. ids mixes live and glacier ids indiscriminately
    # (a caller cannot tell which is which without this), so both are
    # always checked; the wrong table simply never matches an id from the
    # other.
    attached |= set(
        (
            await session.execute(
                select(GlacierAttachment.glacier_message_id)
                .where(GlacierAttachment.glacier_message_id.in_(ids))
                .distinct()
            )
        ).scalars()
    )
    latest_rows = (
        await session.execute(
            select(Verdict.mail_id, Verdict.is_spam)
            .where(Verdict.mail_id.in_(ids))
            .order_by(Verdict.mail_id, desc(Verdict.created_at))
            .distinct(Verdict.mail_id)
        )
    ).all()
    latest = {mail_id: is_spam for mail_id, is_spam in latest_rows}
    return {mid: RowMarks(mid in attached, latest.get(mid)) for mid in ids}


async def list_tags_for_mails(
    session: AsyncSession, mail_ids: Sequence[uuid.UUID],
) -> dict[uuid.UUID, list[MailTag]]:
    """
    Every tag for a set of messages, in one query rather than one per
    message -- get_thread's and get_message's own shape, the same
    reasoning as list_row_marks above.

    Returns:
        A (possibly empty) list for every id given
    """
    ids = list(mail_ids)
    if not ids:
        return {}
    result = await session.execute(select(MailTag).where(MailTag.mail_id.in_(ids)))
    grouped: dict[uuid.UUID, list[MailTag]] = {mid: [] for mid in ids}
    for tag in result.scalars().all():
        grouped[tag.mail_id].append(tag)
    return grouped


async def list_attachments_for_mails(
    session: AsyncSession, message_ids: Sequence[uuid.UUID], *, with_data: bool = False,
) -> dict[uuid.UUID, list[Attachment | GlacierAttachment]]:
    """Every attachment for a set of messages, in one query per table. See
    list_tags_for_mails for why this exists alongside AttachmentRepository's
    own per-message get_by_message_id.

    The bytes are left out unless `with_data` asks for them (a forward):
    loading a row opens every sealed column it carries, on the event loop.

    ids mixes live and glacier message ids indiscriminately (a caller
    cannot tell which is which without checking both tables) -- a
    GlacierAttachment mirrors Attachment field for field (id, filename,
    content_type, content_id, size_bytes, data), so callers that only
    read those fields need no branch of their own."""
    ids = list(message_ids)
    if not ids:
        return {}
    live = select(Attachment).where(Attachment.message_id.in_(ids))
    glacier = select(GlacierAttachment).where(GlacierAttachment.glacier_message_id.in_(ids))
    if not with_data:
        live = live.options(defer(Attachment.data))
        glacier = glacier.options(defer(GlacierAttachment.data))
    result = await session.execute(live)
    grouped: dict[uuid.UUID, list[Attachment | GlacierAttachment]] = {mid: [] for mid in ids}
    for attachment in result.scalars().all():
        grouped[attachment.message_id].append(attachment)
    glacier_result = await session.execute(glacier)
    for glacier_attachment in glacier_result.scalars().all():
        grouped[glacier_attachment.glacier_message_id].append(glacier_attachment)
    return grouped


async def list_latest_verdicts_for_mails(
    session: AsyncSession, mail_ids: Sequence[uuid.UUID],
) -> dict[uuid.UUID, Verdict]:
    """The latest verdict per message for a set of messages, in one query --
    same DISTINCT ON shape as list_row_marks's own verdict half, but
    returning the full row rather than just is_spam. Messages never
    classified are simply absent from the result."""
    ids = list(mail_ids)
    if not ids:
        return {}
    result = await session.execute(
        select(Verdict)
        .where(Verdict.mail_id.in_(ids))
        .order_by(Verdict.mail_id, desc(Verdict.created_at))
        .distinct(Verdict.mail_id)
    )
    return {verdict.mail_id: verdict for verdict in result.scalars().all()}


class SyncNotificationRepository:
    """Repository for sync_notifications read operations.

    Writes go through postimap/actions.py -- acknowledged_at is the only
    consumer-writable column and even that is a contract write, not a plain
    UPDATE issued from here.
    """

    def __init__(self, db: DatabaseConnection) -> None:
        """
        Initialize repository with database connection.

        Args:
            db: Database connection instance
        """
        self._db = db

    async def list_for_account(
        self, account_id: uuid.UUID, *, unacknowledged_only: bool = False, limit: int = 100,
    ) -> list[SyncNotification]:
        """
        List notifications for an account, newest first.

        Args:
            account_id: Account to list notifications for
            unacknowledged_only: Only rows with acknowledged_at IS NULL --
                the query the partial index on this table exists for
            limit: Maximum rows to return

        Returns:
            SyncNotification rows, newest first
        """
        async with self._db.session() as session:
            stmt = (
                select(SyncNotification)
                .where(SyncNotification.account_id == account_id)
                # id as a tiebreaker: two rows written in the same transaction
                # share PostgreSQL's transaction-frozen now(), so created_at
                # alone leaves their order unspecified.
                .order_by(desc(SyncNotification.created_at), desc(SyncNotification.id))
                .limit(limit)
            )
            if unacknowledged_only:
                stmt = stmt.where(SyncNotification.acknowledged_at.is_(None))
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def unacknowledged_count(self, account_id: uuid.UUID) -> int:
        """Count of unacknowledged notifications for an account -- a bell badge."""
        async with self._db.session() as session:
            result = await session.execute(
                select(func.count(SyncNotification.id)).where(
                    SyncNotification.account_id == account_id,
                    SyncNotification.acknowledged_at.is_(None),
                )
            )
            return result.scalar_one()

    async def list_all(
        self, account_ids: Collection[uuid.UUID], *, unacknowledged_only: bool = False,
        limit: int = 100,
    ) -> list[SyncNotification]:
        """
        The notifications of several accounts in one list, newest first --
        inactive accounts included, since the folder-delete guard a
        notification can block is account-wide whether the account is
        active or not.

        Args:
            account_ids: The accounts to list for (a caller's own)
            unacknowledged_only: Only rows with acknowledged_at IS NULL
            limit: Maximum rows to return

        Returns:
            SyncNotification rows, newest first
        """
        async with self._db.session() as session:
            stmt = (
                select(SyncNotification)
                .where(SyncNotification.account_id.in_(account_ids))
                .order_by(desc(SyncNotification.created_at), desc(SyncNotification.id))
                .limit(limit)
            )
            if unacknowledged_only:
                stmt = stmt.where(SyncNotification.acknowledged_at.is_(None))
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def unacknowledged_count_for(self, account_ids: Collection[uuid.UUID]) -> int:
        """Unacknowledged notifications across several accounts, inactive
        ones included -- the badge's count over one user's accounts."""
        async with self._db.session() as session:
            result = await session.execute(
                select(func.count(SyncNotification.id)).where(
                    SyncNotification.account_id.in_(account_ids),
                    SyncNotification.acknowledged_at.is_(None),
                )
            )
            return result.scalar_one()


class AttachmentRepository:
    """Repository for Attachment read operations."""

    def __init__(self, db: DatabaseConnection) -> None:
        """
        Initialize repository with database connection.

        Args:
            db: Database connection instance
        """
        self._db = db

    async def get_by_message_id(self, message_id: uuid.UUID) -> list[Attachment]:
        """
        Get all attachments for a message.

        Args:
            message_id: Parent message UUID

        Returns:
            List of Attachment objects
        """
        async with self._db.session() as session:
            result = await session.execute(
                select(Attachment).where(Attachment.message_id == message_id)
            )
            return list(result.scalars().all())


class TagRepository:
    """Repository for MailTag CRUD operations."""

    def __init__(self, db: DatabaseConnection) -> None:
        """
        Initialize repository with database connection.

        Args:
            db: Database connection instance
        """
        self._db = db

    async def add_tag(
        self,
        mail_id: uuid.UUID,
        tag_name: str,
        source: TagSource,
    ) -> MailTag:
        """
        Add a tag to a message (idempotent via upsert).

        Args:
            mail_id: Message to tag (FK column is still mail_id)
            tag_name: Tag string
            source: Where this tag came from

        Returns:
            The MailTag (existing or new)
        """
        values: dict[str, Any] = {
            "mail_id": mail_id,
            "tag_name": tag_name,
            "source": source,
        }
        async with self._db.session() as session:
            stmt = (
                pg_insert(MailTag)
                .values(**values)
                .on_conflict_do_nothing(constraint="uq_mail_tag")
                .returning(MailTag)
            )
            result = await session.execute(stmt)
            tag = result.scalar_one_or_none()
            if tag is not None:
                return tag

            # Already existed, fetch it
            fetch = await session.execute(
                select(MailTag).where(
                    MailTag.mail_id == mail_id,
                    MailTag.tag_name == tag_name,
                )
            )
            return fetch.scalar_one()

    async def remove_tag(
        self,
        mail_id: uuid.UUID,
        tag_name: str,
    ) -> bool:
        """
        Remove a tag from a message.

        Args:
            mail_id: Message UUID (FK column name)
            tag_name: Tag to remove

        Returns:
            True if tag was removed, False if not found
        """
        async with self._db.session() as session:
            stmt = delete(MailTag).where(
                MailTag.mail_id == mail_id,
                MailTag.tag_name == tag_name,
            )
            result = await session.execute(stmt)
            return bool(result.rowcount > 0)  # type: ignore[attr-defined]

    async def get_tags_for_mail(self, mail_id: uuid.UUID) -> list[MailTag]:
        """
        Get all tags for a message.

        Args:
            mail_id: Message UUID (FK column name)

        Returns:
            List of MailTag objects
        """
        async with self._db.session() as session:
            result = await session.execute(
                select(MailTag).where(MailTag.mail_id == mail_id)
            )
            return list(result.scalars().all())


# Calendar alert kinds, which live in the calendar and the invitations list
# rather than the bell: never listed or counted there (list_recent,
# unseen_counts_by_kind and the badge built on it, dismiss_all), while
# lookup keeps answering for them -- a phone withdraws every shown
# notification lookup does not report as live.
_OUT_OF_BELL_KINDS = ("reminder", "invitation")

# The device switch each calendar alert kind needs. Such an alert is pushed
# only to a device whose switch is on (list_for_alert), and only that device
# is asked to withdraw it (withdrawn_kinds): an app build that predates the
# kind fails to read a reminder id in `resolved`, and ids it can never be
# showing would crowd out the mail ids it can.
_KIND_SWITCHES = {
    "reminder": PushSubscription.reminders_enabled,
    "invitation": PushSubscription.invitations_enabled,
}

# Every kind whose banners a push's `resolved` withdraws.
_WITHDRAWN_KINDS = ("mail", "assistant_waiting", *_OUT_OF_BELL_KINDS)


def withdrawn_kinds(sub: PushSubscription) -> tuple[str, ...]:
    """The alert kinds a push's `resolved` names to this device: those whose
    banners it can be showing, a calendar kind only while its switch is on."""
    return tuple(
        kind for kind in _WITHDRAWN_KINDS
        if (switch := _KIND_SWITCHES.get(kind)) is None or getattr(sub, switch.key)
    )

# A reminder alert's dedupe_key is this prefix plus the reminder id it
# announces (alerts/calendar_reminders.py).
REMINDER_DEDUPE_PREFIX = "reminder:"

# An invitation alert's dedupe_key is this prefix plus the account id and
# msg_key of its mail, the same pair its mail alert's key names
# (alerts/calendar_invitations.py).
INVITATION_DEDUPE_PREFIX = "invitation:"


class AlertRepository:
    """Repository for the alerts table -- both the durable in-app list and,
    for a mail alert, the fires-exactly-once dedup gate (see Alert's own
    docstring). Owned table, no foreign key onto anything of PostIMAP's."""

    def __init__(self, db: DatabaseConnection) -> None:
        self._db = db

    async def create_mail_alert(
        self,
        *,
        account_id: uuid.UUID,
        message_id: uuid.UUID,
        msg_key: str,
        title: str | None,
        body: str | None,
        folder_id: uuid.UUID | None = None,
        delivered: bool = True,
    ) -> Alert | None:
        """
        Insert a "new mail" alert.

        Delivered immediately by default -- the in-app path has no
        separate dispatch phase of its own (no push subscriptions to
        notify, no VAPID keys), so delivered_at is stamped at insert time
        rather than left for a later pass to claim. `delivered=False` is
        for a message whose final folder is not yet known (see
        alerts/dispatch.py's own docstring on staging vs. immediate
        delivery): the row exists, but delivered_at stays NULL and
        neither list_recent nor unseen_count see it until something calls
        finalize_pending_mail_alerts() and stamps delivered_at itself.

        dedupe_key embeds msg_key rather than message_id, the same reason
        Verdict and MessageEmbedding do: a UIDVALIDITY resync replaces
        every messages.id in a folder, and the row that must never fire
        twice has to survive that. ON CONFLICT DO NOTHING is the entire
        "fires exactly once" mechanism -- ordinary insert, not an upsert,
        whether the row lands delivered or staged.

        Args:
            account_id, message_id: Source coordinates for the alert's URL
            msg_key: The durable key (database/msg_key.py) -- what
                dedupe_key is built from
            title, body: Rendered once here (subject, sender) rather than
                resolved again by every reader of the alert list
            folder_id: What a folder filter (list_recent, unseen_count)
                scopes against -- the same folder the live event and the
                push dispatch already carry. For a staged row this is the
                arrival folder, a placeholder overwritten with the real
                one at finalization.
            delivered: False stages the row instead of delivering it

        Returns:
            The inserted Alert, or None if an alert for this msg_key
            already exists (a resync, not a new arrival)
        """
        dedupe_key = f"mail:{account_id}:{msg_key}"
        now = func.now()
        async with self._db.session() as session:
            stmt = (
                pg_insert(Alert)
                .values(
                    kind="mail",
                    deliver_at=now,
                    delivered_at=now if delivered else None,
                    title=title,
                    body=body,
                    url=f"/?message={message_id}",
                    dedupe_key=dedupe_key,
                    account_id=account_id,
                    user_id=account_owner_of(account_id),
                    message_id=message_id,
                    folder_id=folder_id,
                )
                .on_conflict_do_nothing(constraint="uq_alerts_dedupe_key")
                .returning(Alert)
            )
            result = await session.execute(stmt)
            return result.scalar_one_or_none()

    async def create_invitation_alert(
        self,
        *,
        mail_alert: Alert,
        msg_key: str,
        title: str,
        body: str,
        object_id: uuid.UUID | None,
        recurrence_id: str | None,
    ) -> Alert | None:
        """
        Insert a delivered "invitation" alert beside the mail alert of the
        same message -- see alerts/calendar_invitations.py.

        Its message, account, folder, owner and url are the mail alert's, so
        the folder filter, the read-state resolution and a tap on the web
        treat it as that mail. ON CONFLICT DO NOTHING on dedupe_key makes it
        fire once per mail, as its mail alert does.

        Args:
            mail_alert: The delivered mail alert it stands in for
            msg_key: The mail's durable key, the one its mail alert's
                dedupe_key names
            title, body: The words of the push for a phone that cannot
                open it
            object_id, recurrence_id: The event it is about, None when the
                invitation reached no calendar

        Returns:
            The inserted Alert, or None if this mail already raised one
        """
        now = func.now()
        async with self._db.session() as session:
            stmt = (
                pg_insert(Alert)
                .values(
                    kind="invitation",
                    deliver_at=now,
                    delivered_at=now,
                    title=title,
                    body=body,
                    url=mail_alert.url,
                    dedupe_key=f"{INVITATION_DEDUPE_PREFIX}{mail_alert.account_id}:{msg_key}",
                    account_id=mail_alert.account_id,
                    user_id=mail_alert.user_id,
                    message_id=mail_alert.message_id,
                    folder_id=mail_alert.folder_id,
                    object_id=object_id,
                    recurrence_id=recurrence_id,
                )
                .on_conflict_do_nothing(constraint="uq_alerts_dedupe_key")
                .returning(Alert)
            )
            result = await session.execute(stmt)
            return result.scalar_one_or_none()

    async def create_outbox_stalled_alert(
        self, *, account_id: uuid.UUID, dedupe_key: str, title: str, body: str,
    ) -> Alert | None:
        """
        Insert a delivered "outbox_stalled" alert -- see outbox/stalled.py.

        No folder_id, so no folder filter ever hides it: a message stuck on
        its way out matters whichever folders a device alerts for. The same
        ON CONFLICT DO NOTHING on dedupe_key as a mail alert is what makes
        it fire once per stuck row.

        Returns:
            The inserted Alert, or None if this row was already alerted on
        """
        now = func.now()
        async with self._db.session() as session:
            stmt = (
                pg_insert(Alert)
                .values(
                    kind="outbox_stalled",
                    deliver_at=now,
                    delivered_at=now,
                    title=title,
                    body=body,
                    dedupe_key=dedupe_key,
                    account_id=account_id,
                    user_id=account_owner_of(account_id),
                )
                .on_conflict_do_nothing(constraint="uq_alerts_dedupe_key")
                .returning(Alert)
            )
            result = await session.execute(stmt)
            return result.scalar_one_or_none()

    async def create_instance_alert(
        self, *, kind: str, dedupe_key: str, title: str, body: str,
    ) -> Alert | None:
        """
        Insert a delivered alert about the instance itself -- an AI provider
        that stayed suspended (alerts/provider_health.py), an account nobody
        owns (alerts/ownerless.py).

        It belongs to no account, no user and no folder: it is the admins'
        (alerts/audience.py), and no folder filter ever hides it. dedupe_key
        names what it is about, so it fires once for it.

        Returns:
            The inserted Alert, or None if this was already alerted on
        """
        now = func.now()
        async with self._db.session() as session:
            stmt = (
                pg_insert(Alert)
                .values(
                    kind=kind,
                    deliver_at=now,
                    delivered_at=now,
                    title=title,
                    body=body,
                    dedupe_key=dedupe_key,
                )
                .on_conflict_do_nothing(constraint="uq_alerts_dedupe_key")
                .returning(Alert)
            )
            result = await session.execute(stmt)
            return result.scalar_one_or_none()

    async def create_user_alert(
        self, *, user_id: uuid.UUID, kind: str, dedupe_key: str, title: str, body: str,
        url: str | None = None, object_id: uuid.UUID | None = None,
    ) -> Alert | None:
        """
        Insert a delivered alert addressed to one user and about no account
        -- an access key of theirs that was refused (alerts/access_key_refused.py),
        a chat of theirs waiting for an answer (alerts/assistant_waiting.py).

        dedupe_key names what it is about, so it fires once for it. `url` is
        where tapping it opens; `object_id` the thing it is about.

        Returns:
            The inserted Alert, or None if this was already alerted on
        """
        now = func.now()
        async with self._db.session() as session:
            stmt = (
                pg_insert(Alert)
                .values(
                    kind=kind, deliver_at=now, delivered_at=now, title=title, body=body,
                    dedupe_key=dedupe_key, user_id=user_id, url=url, object_id=object_id,
                )
                .on_conflict_do_nothing(constraint="uq_alerts_dedupe_key")
                .returning(Alert)
            )
            result = await session.execute(stmt)
            return result.scalar_one_or_none()

    async def create_glacier_conflict_alert(
        self, *, account_id: uuid.UUID, message_id: uuid.UUID, title: str, body: str,
    ) -> Alert | None:
        """
        Insert a delivered "glacier_conflict" alert -- see glacier/sweep.py.

        A message the automatic sweep can never move: a different message
        already claims its identity in the glacier, which is a permanent
        state until a person acts (not something a retry ever clears, per
        glacier/operations.py's own duplicate_conflict outcome). dedupe_key
        on the live message's id is what makes this fire once rather than
        on every sweep tick the message stays a candidate.

        No folder_id, the same reasoning create_outbox_stalled_alert gives:
        this matters whichever folders a device alerts for.

        Returns:
            The inserted Alert, or None if this message was already
            alerted on
        """
        now = func.now()
        async with self._db.session() as session:
            stmt = (
                pg_insert(Alert)
                .values(
                    kind="glacier_conflict",
                    deliver_at=now,
                    delivered_at=now,
                    title=title,
                    body=body,
                    url=f"/?message={message_id}",
                    dedupe_key=f"glacier-conflict:{message_id}",
                    account_id=account_id,
                    user_id=account_owner_of(account_id),
                    message_id=message_id,
                )
                .on_conflict_do_nothing(constraint="uq_alerts_dedupe_key")
                .returning(Alert)
            )
            result = await session.execute(stmt)
            return result.scalar_one_or_none()

    async def create_webhook_failed_alert(
        self, *, account_id: uuid.UUID, message_id: uuid.UUID | None, dedupe_key: str,
        title: str, body: str,
    ) -> Alert | None:
        """
        Insert a delivered "webhook_failed" alert -- see webhooks/worker.py.

        A webhook delivery that gave up for good: a response that will not
        change on retry, or a transient failure that outlasted its
        attempts. dedupe_key carries the delivery id and its manual-retry
        generation, so it fires once per giving-up. No folder_id, the same
        reasoning create_outbox_stalled_alert gives.

        Returns:
            The inserted Alert, or None if this giving-up was already
            alerted on
        """
        now = func.now()
        async with self._db.session() as session:
            stmt = (
                pg_insert(Alert)
                .values(
                    kind="webhook_failed",
                    deliver_at=now,
                    delivered_at=now,
                    title=title,
                    body=body,
                    url=f"/?message={message_id}" if message_id is not None else None,
                    dedupe_key=dedupe_key,
                    account_id=account_id,
                    user_id=account_owner_of(account_id),
                    message_id=message_id,
                )
                .on_conflict_do_nothing(constraint="uq_alerts_dedupe_key")
                .returning(Alert)
            )
            result = await session.execute(stmt)
            return result.scalar_one_or_none()

    async def list_recent(
        self, scope: Scope, *, limit: int = 50, folder_ids: list[uuid.UUID] | None = None,
        unseen_only: bool = False,
    ) -> list[Alert]:
        """
        The bell's durable alert list, newest first -- delivered_at rather
        than deliver_at, since a row delivered later has not happened yet
        and does not belong in this list until it has. Calendar kinds are
        never listed (_OUT_OF_BELL_KINDS).

        Args:
            scope: Whose alerts (alerts/audience.py's alert_visible_to)
            limit: Max rows
            folder_ids: The same "which folders alert" preference the SSE
                and push paths already compute (use-push.ts's
                useEffectiveAlertFolderIds) -- None (the caller's own
                folder scope is unrestricted) skips the filter entirely;
                a list, possibly empty, restricts to alerts whose
                folder_id is in it. A row with no folder_id (a reminder,
                or one that predates the column) always passes, since a
                folder preference has nothing to say about it.
            unseen_only: Only rows with dismissed_at IS NULL -- what the
                bell badge (unseen_count) itself counts, so a caller that
                needs its list and its count to agree can ask for exactly
                that rather than a plain recent page that may not even
                contain every unseen row.

        Returns:
            Alerts ordered (delivered_at DESC, id DESC), delivered only
        """
        async with self._db.session() as session:
            stmt = select(Alert).where(
                Alert.delivered_at.is_not(None), Alert.kind.not_in(_OUT_OF_BELL_KINDS),
                alert_visible_to(scope),
            )
            if unseen_only:
                stmt = stmt.where(Alert.dismissed_at.is_(None))
            if folder_ids is not None:
                stmt = stmt.where(
                    or_(Alert.folder_id.is_(None), Alert.folder_id.in_(folder_ids)),
                )
            stmt = stmt.order_by(desc(Alert.delivered_at), desc(Alert.id)).limit(limit)
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def unseen_counts_by_kind(
        self, scope: Scope, *, folder_ids: list[uuid.UUID] | None = None,
        arrival_folders_only: bool = False,
    ) -> dict[str, int]:
        """
        How many of the scope's delivered alerts of each kind have not been
        dismissed yet -- what the bell's badge is computed from, per kind
        since not every kind is new mail. folder_ids is the same filter list_recent takes,
        for the same reason: the badge and the list it counts must agree
        on what's in scope.

        arrival_folders_only scopes to the folders mail arrives in instead
        -- what a push subscription with no alert_folder_ids of its own is
        pushed for (PushSubscriptionRepository.list_for_alert), so a device
        badge counts what that device was notified about. A row with no
        folder_id always passes either filter. Calendar kinds are never
        counted (_OUT_OF_BELL_KINDS).
        """
        async with self._db.session() as session:
            stmt = (
                select(Alert.kind, func.count(Alert.id))
                .where(
                    Alert.delivered_at.is_not(None), Alert.dismissed_at.is_(None),
                    Alert.kind.not_in(_OUT_OF_BELL_KINDS), alert_visible_to(scope),
                )
                .group_by(Alert.kind)
            )
            if folder_ids is not None:
                stmt = stmt.where(
                    or_(Alert.folder_id.is_(None), Alert.folder_id.in_(folder_ids)),
                )
            if arrival_folders_only:
                stmt = stmt.where(
                    or_(Alert.folder_id.is_(None), _is_arrival_folder(Alert.folder_id)),
                )
            return {kind: count for kind, count in (await session.execute(stmt)).all()}

    async def lookup(self, scope: Scope, alert_ids: Sequence[uuid.UUID]) -> list[Alert]:
        """The scope's alerts among these ids that still exist, in any
        state -- a device holding shown notifications asks which of them
        are still worth showing."""
        if not alert_ids:
            return []
        async with self._db.session() as session:
            stmt = select(Alert).where(Alert.id.in_(list(alert_ids)), alert_visible_to(scope))
            return list((await session.execute(stmt)).scalars().all())

    async def recently_resolved(
        self, scope: Scope, *, kinds: Sequence[str], limit: int, within: timedelta,
    ) -> list[uuid.UUID]:
        """
        The scope's alerts of these kinds dismissed or resolved within the
        given window -- mail read elsewhere, a chat no longer waiting, a
        reminder or invitation that stopped mattering -- newest first, as a
        push carries them. `kinds` is what the receiving device withdraws
        (withdrawn_kinds).
        """
        async with self._db.session() as session:
            stmt = (
                select(Alert.id)
                .where(
                    Alert.kind.in_(kinds),
                    Alert.dismissed_at > func.now() - within,
                    alert_visible_to(scope),
                )
                .order_by(desc(Alert.dismissed_at), desc(Alert.id))
                .limit(limit)
            )
            return list((await session.execute(stmt)).scalars().all())

    async def recently_resolved_reminder_ids(
        self, scope: Scope, *, limit: int, within: timedelta,
    ) -> list[str]:
        """
        The reminder ids (calendar/reminders.py) of the scope's reminder
        alerts dismissed within the given window, newest first: what a
        push's `resolved` carries after the alert ids, so a phone also
        withdraws its own copy of exactly that firing.
        """
        async with self._db.session() as session:
            stmt = (
                select(Alert.dedupe_key)
                .where(
                    Alert.kind == "reminder",
                    Alert.dismissed_at > func.now() - within,
                    alert_visible_to(scope),
                )
                .order_by(desc(Alert.dismissed_at), desc(Alert.id))
                .limit(limit)
            )
            keys = (await session.execute(stmt)).scalars().all()
        return [key.removeprefix(REMINDER_DEDUPE_PREFIX) for key in keys]

    async def unseen_count(
        self, scope: Scope, *, folder_ids: list[uuid.UUID] | None = None,
    ) -> int:
        """Every kind's unseen_counts_by_kind, added up."""
        return sum((await self.unseen_counts_by_kind(scope, folder_ids=folder_ids)).values())

    async def dismiss(self, scope: Scope, alert_id: uuid.UUID) -> bool:
        """
        Mark one of the scope's alerts dismissed. Idempotent -- dismissing
        an already-dismissed alert (two browsers, the same click twice) is
        not an error, it does nothing on the second call.

        Returns:
            True if this call is what dismissed it, False if it was
            already dismissed, does not exist or is not the scope's
        """
        async with self._db.session() as session:
            stmt = (
                update(Alert)
                .where(
                    Alert.id == alert_id, Alert.dismissed_at.is_(None), alert_visible_to(scope),
                )
                .values(dismissed_at=func.now())
            )
            result = await session.execute(stmt)
            return bool(result.rowcount > 0)  # type: ignore[attr-defined]

    async def dismiss_all(
        self, scope: Scope, *, kinds: list[str] | None = None,
    ) -> list[uuid.UUID]:
        """Mark every currently-undismissed, delivered alert of the scope's
        dismissed.

        Args:
            scope: Whose alerts
            kinds: Only alerts of these kinds; None dismisses every kind the
                bell lists, never a calendar kind (_OUT_OF_BELL_KINDS),
                whose banner clearing the bell must not withdraw

        Returns:
            The ids of the alerts this call dismissed
        """
        async with self._db.session() as session:
            stmt = (
                update(Alert)
                .where(
                    Alert.delivered_at.is_not(None), Alert.dismissed_at.is_(None),
                    alert_visible_to(scope),
                )
                .values(dismissed_at=func.now())
                .returning(Alert.id)
            )
            if kinds is not None:
                stmt = stmt.where(Alert.kind.in_(kinds))
            else:
                stmt = stmt.where(Alert.kind.not_in(_OUT_OF_BELL_KINDS))
            result = await session.execute(stmt)
            return list(result.scalars().all())


def _is_arrival_folder(folder_id: Any) -> Any:
    """SQL: the folder is one mail arrives in -- its effective special use
    unset or "inbox" (a folder no longer mirrored counts, since nothing
    says otherwise). The default scope of a device that never narrowed
    its own, the same as isArrivalFolder in the web's alert-prefs.ts."""
    from mail_verdict.core.folder_roles import effective_role

    effective_special_use = (
        select(effective_role())
        .select_from(Folder)
        .outerjoin(FolderPrefs, Folder.id == FolderPrefs.folder_id)
        .where(Folder.id == folder_id)
        .scalar_subquery()
    )
    return or_(effective_special_use.is_(None), effective_special_use == "inbox")


def _subscribers_of(audience: str) -> ColumnElement[bool]:
    """SQL: the subscription is a device of this audience (alerts/audience.py)
    -- the user's own, or any enabled admin's for ADMIN_RING_KEY."""
    if audience == ADMIN_RING_KEY:
        return PushSubscription.user_id.in_(admin_user_ids())
    return PushSubscription.user_id == uuid.UUID(audience)


def _reported_time_zone(time_zone: str) -> dict[str, Any]:
    """The columns a device reporting its zone writes on its existing row:
    the zone, and the moment it changed -- only when it differs from the
    stored one, so a device that keeps reporting the same zone does not
    take the user's zone back from one that reported a new zone since."""
    return {
        "time_zone": time_zone,
        "time_zone_changed_at": case(
            (PushSubscription.time_zone.is_distinct_from(time_zone), func.now()),
            else_=PushSubscription.time_zone_changed_at,
        ),
    }


class PushSubscriptionRepository:
    """Repository for push_subscriptions -- one device's push registration,
    browser or native app, and the per-device preferences that ride along
    on the same row (see the model's own docstring for why). A device is
    its user's: user_id is whoever registered it last."""

    def __init__(self, db: DatabaseConnection) -> None:
        self._db = db

    async def upsert(
        self,
        user_id: uuid.UUID,
        *,
        endpoint: str,
        p256dh: str,
        auth: str,
        label: str | None,
        sign_in_id: uuid.UUID | None = None,
        read_sync: bool = False,
        time_zone: str | None = None,
    ) -> PushSubscription:
        """
        Register a subscription, or refresh one already registered at
        this endpoint -- a browser re-subscribing after clearing its own
        storage, or PushManager rotating the endpoint under an
        unchanged registration, both look like this rather than a
        second device appearing. A browser someone else signs in on
        becomes theirs. `sign_in_id` is the sign-in registering it
        (auth/sign_ins.py), recorded on every refresh; so is `read_sync`.
        A `time_zone` of None leaves the stored zone alone.

        Returns:
            The subscription row, existing or newly inserted
        """
        refreshed: dict[str, Any] = {
            "p256dh": p256dh,
            "auth": auth,
            "failed_at": None,
            "last_seen_at": func.now(),
            "user_id": user_id,
            "sign_in_id": sign_in_id,
            "read_sync": read_sync,
        }
        if time_zone is not None:
            refreshed |= _reported_time_zone(time_zone)
        async with self._db.session() as session:
            stmt = (
                pg_insert(PushSubscription)
                .values(
                    endpoint=endpoint, p256dh=p256dh, auth=auth, label=label,
                    last_seen_at=func.now(), user_id=user_id, sign_in_id=sign_in_id,
                    read_sync=read_sync, time_zone=time_zone,
                    time_zone_changed_at=func.now() if time_zone is not None else None,
                )
                .on_conflict_do_update(index_elements=["endpoint"], set_=refreshed)
                .returning(PushSubscription)
            )
            result = await session.execute(stmt)
            return result.scalar_one()

    async def upsert_native(
        self,
        user_id: uuid.UUID,
        *,
        installation_id: uuid.UUID,
        relay_url: str,
        encrypted_relay_ticket: bytes,
        encrypted_content_key: bytes,
        label: str | None,
        muted_channels: list[str] | None,
        sign_in_id: uuid.UUID | None = None,
        time_zone: str | None = None,
    ) -> PushSubscription:
        """
        Register a native device, or refresh the one already registered
        under this installation id -- the app re-registers whenever its
        device token or relay ticket changes, and at least daily. A phone
        someone else signs in on becomes theirs. `sign_in_id` is the sign-in
        registering it (auth/sign_ins.py), recorded on every refresh.

        The relay address, ticket and key always take the new values. A
        label, muted_channels or time_zone of None leaves a registered
        device's own value alone (a new device starts with no label,
        nothing muted and no zone), so a refresh never undoes a change made
        from another client.

        Returns:
            The subscription row, existing or newly inserted
        """
        refreshed: dict[str, Any] = {
            "relay_url": relay_url,
            "encrypted_relay_ticket": encrypted_relay_ticket,
            "encrypted_content_key": encrypted_content_key,
            "failed_at": None,
            "last_seen_at": func.now(),
            "user_id": user_id,
            "sign_in_id": sign_in_id,
        }
        if label is not None:
            refreshed["label"] = label
        if muted_channels is not None:
            refreshed["muted_channels"] = muted_channels
        if time_zone is not None:
            refreshed |= _reported_time_zone(time_zone)
        async with self._db.session() as session:
            stmt = (
                pg_insert(PushSubscription)
                .values(
                    transport="native", installation_id=installation_id, relay_url=relay_url,
                    encrypted_relay_ticket=encrypted_relay_ticket,
                    encrypted_content_key=encrypted_content_key, label=label,
                    muted_channels=muted_channels or [], last_seen_at=func.now(),
                    user_id=user_id, sign_in_id=sign_in_id, time_zone=time_zone,
                    time_zone_changed_at=func.now() if time_zone is not None else None,
                )
                .on_conflict_do_update(
                    index_elements=["installation_id"],
                    index_where=PushSubscription.installation_id.is_not(None),
                    set_=refreshed,
                )
                .returning(PushSubscription)
            )
            result = await session.execute(stmt)
            return result.scalar_one()

    async def list_native(self, audience: str) -> list[PushSubscription]:
        """The native (phone) devices of an audience (alerts/audience.py) --
        what a read-sync push goes to."""
        async with self._db.session() as session:
            stmt = select(PushSubscription).where(
                PushSubscription.transport == "native", _subscribers_of(audience),
            )
            return list((await session.execute(stmt)).scalars().all())

    async def list_webpush(self, audience: str) -> list[PushSubscription]:
        """The Web Push devices of an audience that handle a read-sync (the
        Android helper-app path, not a browser) -- what a read-sync goes to
        besides the native ones."""
        async with self._db.session() as session:
            stmt = select(PushSubscription).where(
                PushSubscription.transport == "webpush",
                PushSubscription.read_sync.is_(True),
                _subscribers_of(audience),
            )
            return list((await session.execute(stmt)).scalars().all())

    async def list_for_user(self, user_id: uuid.UUID) -> list[PushSubscription]:
        """A user's registered devices, newest first -- the Settings page's
        own device list."""
        async with self._db.session() as session:
            stmt = (
                select(PushSubscription)
                .where(PushSubscription.user_id == user_id)
                .order_by(desc(PushSubscription.created_at))
            )
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def get(self, subscription_id: uuid.UUID) -> PushSubscription | None:
        async with self._db.session() as session:
            stmt = select(PushSubscription).where(PushSubscription.id == subscription_id)
            return (await session.execute(stmt)).scalar_one_or_none()

    async def update_prefs(
        self,
        subscription_id: uuid.UUID,
        *,
        alert_folder_ids: list[uuid.UUID] | None | Literal["unset"] = "unset",
        reminders_enabled: bool | None = None,
        label: str | None | Literal["unset"] = "unset",
        muted_channels: list[str] | None = None,
        invitations_enabled: bool | None = None,
        time_zone: str | None = None,
    ) -> PushSubscription | None:
        """
        Update one device's own preferences. Every argument defaults to
        leaving its column untouched (`"unset"`/`None` sentinels) rather
        than requiring the caller to re-send the whole row -- a PATCH
        naming only `reminders_enabled` must not silently null out
        `alert_folder_ids`.

        Returns:
            The updated row, or None if subscription_id does not exist
        """
        values: dict[str, Any] = {}
        if alert_folder_ids != "unset":
            values["alert_folder_ids"] = alert_folder_ids
        if reminders_enabled is not None:
            values["reminders_enabled"] = reminders_enabled
        if invitations_enabled is not None:
            values["invitations_enabled"] = invitations_enabled
        if label != "unset":
            values["label"] = label
        if muted_channels is not None:
            values["muted_channels"] = muted_channels
        if time_zone is not None:
            values |= _reported_time_zone(time_zone)
        if not values:
            return await self.get(subscription_id)
        async with self._db.session() as session:
            stmt = (
                update(PushSubscription)
                .where(PushSubscription.id == subscription_id)
                .values(**values)
                .returning(PushSubscription)
            )
            result = await session.execute(stmt)
            return result.scalar_one_or_none()

    async def latest_time_zone(self, user_id: uuid.UUID) -> str | None:
        """The user's zone: the one their devices reported most recently
        as a change (the model's time_zone_changed_at), None when no
        device has reported one."""
        async with self._db.session() as session:
            stmt = (
                select(PushSubscription.time_zone)
                .where(
                    PushSubscription.user_id == user_id,
                    PushSubscription.time_zone.is_not(None),
                )
                .order_by(
                    PushSubscription.time_zone_changed_at.desc().nulls_last(),
                    desc(PushSubscription.id),
                )
                .limit(1)
            )
            return (await session.execute(stmt)).scalar_one_or_none()

    async def takes_invitations(self, user_id: uuid.UUID) -> bool:
        """Whether the user has at least one device that takes invitation
        alerts -- the people an invitation mail raises one for."""
        async with self._db.session() as session:
            stmt = select(
                select(PushSubscription.id)
                .where(
                    PushSubscription.user_id == user_id,
                    PushSubscription.invitations_enabled.is_(True),
                )
                .exists()
            )
            return bool(await session.scalar(stmt))

    async def reminder_user_ids(self) -> set[uuid.UUID]:
        """The users with at least one device that takes reminder alerts --
        the people the reminder producer writes rows for."""
        async with self._db.session() as session:
            stmt = (
                select(PushSubscription.user_id)
                .where(PushSubscription.reminders_enabled.is_(True))
                .distinct()
            )
            return set((await session.execute(stmt)).scalars().all())

    async def delete(self, subscription_id: uuid.UUID) -> bool:
        """
        Unregister a device -- the browser's own unsubscribe, or a stale
        endpoint a push send discovered is gone (see push/send.py).

        Returns:
            True if a row was deleted
        """
        async with self._db.session() as session:
            stmt = delete(PushSubscription).where(PushSubscription.id == subscription_id)
            result = await session.execute(stmt)
            return bool(result.rowcount)  # type: ignore[attr-defined]

    async def mark_seen(self, subscription_id: uuid.UUID) -> None:
        """A push to this subscription succeeded -- clear any prior
        failure and refresh last_seen_at."""
        async with self._db.session() as session:
            await session.execute(
                update(PushSubscription)
                .where(PushSubscription.id == subscription_id)
                .values(last_seen_at=func.now(), failed_at=None)
            )

    async def mark_failed(self, subscription_id: uuid.UUID) -> None:
        """A push to this subscription failed for a reason other than the
        protocol's own unsubscribe signal (404/410, handled by deleting
        the row instead) -- stamped rather than retried, since an alert is
        time-sensitive and the next arrival will simply try again."""
        async with self._db.session() as session:
            await session.execute(
                update(PushSubscription)
                .where(PushSubscription.id == subscription_id)
                .values(failed_at=func.now())
            )

    async def list_for_alert(
        self, audience: str, *, kind: str, folder_id: uuid.UUID | None,
        invitation_raised: bool = False,
    ) -> list[PushSubscription]:
        """
        The audience's subscriptions eligible to receive a given alert --
        the server-side filter that makes "which folders alert" and "do
        reminders alert at all" real per-device preferences rather than a
        client-side approximation (see the model's own docstring).

        Args:
            audience: Who the alert is for (alerts/audience.py)
            kind: The alert's kind. "reminder" and "invitation" reach only
                a device that opted in (reminders_enabled,
                invitations_enabled); "invitation" stands in for the mail
                alert of its message and takes the same folder filter.
            folder_id: The mail or invitation alert's folder, for the
                alert_folder_ids filter. Ignored for every other kind.
                A subscription with no explicit alert_folder_ids
                only matches an arrival folder (special_use effectively
                unset or "inbox") -- the same default the client resolves
                to for a browser with no subscription yet (see
                isArrivalFolder in alert-prefs.ts) -- so a freshly
                registered device isn't pushed its own Sent, Drafts,
                Trash and Junk. A "mail" alert with no folder_id (the
                originating message already gone) only reaches a
                subscription that alerts for every folder -- a scoped
                subscription cannot confirm a folder it was never told,
                and neither can a null-scoped one confirm an unknown
                folder is an arrival folder.
            invitation_raised: For a "mail" alert, that its message
                raised an invitation alert: a device that takes invitations
                gets that one instead and is left out here.

        A device that muted the alert's channel (push/channels.py) is left
        out, for every kind that has one.
        """
        async with self._db.session() as session:
            stmt = select(PushSubscription).where(_subscribers_of(audience))
            channel = channel_for_kind(kind)
            if channel is not None:
                stmt = stmt.where(
                    not_(PushSubscription.muted_channels.any(channel)),  # type: ignore[arg-type]
                )
            switch = _KIND_SWITCHES.get(kind)
            if switch is not None:
                stmt = stmt.where(switch.is_(True))
            elif kind == "mail" and invitation_raised:
                stmt = stmt.where(PushSubscription.invitations_enabled.is_not(True))
            if kind in ("mail", "invitation"):
                if folder_id is not None:
                    stmt = stmt.where(
                        or_(
                            PushSubscription.alert_folder_ids.any(folder_id),  # type: ignore[arg-type]
                            and_(
                                PushSubscription.alert_folder_ids.is_(None),
                                _is_arrival_folder(folder_id),
                            ),
                        )
                    )
                else:
                    stmt = stmt.where(PushSubscription.alert_folder_ids.is_(None))
            result = await session.execute(stmt)
            return list(result.scalars().all())

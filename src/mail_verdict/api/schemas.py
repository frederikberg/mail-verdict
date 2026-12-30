"""
Pydantic models for REST API request/response schemas.

Provides typed serialization for all API endpoints.

PostIMAP integration: schemas align with PostIMAP-owned tables
(accounts, folders, messages, attachments) plus MailVerdict-owned
preferences tables (account_prefs, folder_prefs).
"""

from __future__ import annotations

import base64
import uuid
from collections.abc import Sequence
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from mail_verdict.calendar import ical
from mail_verdict.core.folder_roles import NO_ROLE, ROLES
from mail_verdict.push.channels import PushChannel
from mail_verdict.push.envelope import CONTENT_KEY_BYTES

# --- Tag / Attachment schemas (referenced by MessageDetail) ---


class TagResponse(BaseModel):
    """Tag on a message."""

    tag_name: str
    source: str

    model_config = {"from_attributes": True}


class AttachmentSummary(BaseModel):
    """Attachment metadata (no data)."""

    id: uuid.UUID
    filename: str | None = None
    content_type: str | None = None
    size_bytes: int | None = None
    content_id: str | None = Field(
        default=None,
        description="The Content-ID without angle brackets -- the value a "
        "cid:<content_id> reference in the body resolves to -- for an "
        "attachment the body shows inline; null for an ordinary one.",
    )

    model_config = {"from_attributes": True}


# --- Verdict schemas (defined before MessageDetail, which embeds one) ---


class VerdictResponse(BaseModel):
    """Verdict detail."""

    id: uuid.UUID
    message_id: uuid.UUID
    is_spam: bool
    model_used: str | None = None
    reasoning: str | None = None
    source: str
    created_at: datetime

    model_config = {"from_attributes": True}


# --- Message schemas ---


class MessageSummary(BaseModel):
    """Message list item (lightweight)."""

    id: uuid.UUID
    account_id: uuid.UUID
    folder_id: uuid.UUID
    thread_id: uuid.UUID
    subject: str | None = None
    from_addr: str | None = None
    to_addrs: Any | None = None
    to_names: list[str | None] = Field(
        default_factory=list,
        description="The name of each entry of to_addrs, in the same order and always as "
        "many: the name the mail was written with, or in a Sent or Drafts folder what the "
        "person's contacts call the address. null where neither has one.",
    )
    received_at: datetime | None = None
    is_seen: bool = False
    is_flagged: bool = False
    is_answered: bool = False
    is_draft: bool = False
    snippet: str | None = None
    pending_sync: bool = False
    is_truncated: bool = False
    has_attachments: bool = Field(description="The message has at least one attachment")
    verdict_is_spam: bool | None = Field(
        description="The latest spam verdict for this message; null if never classified",
    )
    thread_count: int | None = Field(
        default=None,
        description="Number of messages of the thread that are in this list's folder and "
        "filter, only present when threaded=true: what an action on the row's conversation "
        "covers. The number a row shows is conversation_count.",
    )
    conversation_count: int | None = Field(
        default=None,
        description="Number of messages in the whole conversation, in every folder of the "
        "account: as many as GET /messages/{id}/thread returns. Only present when "
        "threaded=true",
    )
    unread_in_thread: int | None = Field(
        default=None,
        description="Unread message count in the thread, only present when threaded=true",
    )
    is_glacier: bool = Field(
        default=False,
        description="This message is in the account's glacier -- it no longer exists on "
        "the mail server and lives on only here.",
    )
    mirrored_at: datetime = Field(
        description=(
            "When this row entered the mirror (messages.created_at). Named "
            "distinctly from received_at -- it is what a selection snapshot "
            "compares against, not when the sender sent the message."
        ),
    )

    model_config = {"from_attributes": True}


class MessageListResponse(BaseModel):
    """Paginated message list response with cursor-based pagination.

    has_more/next_cursor continue OLDER, as they always have. A page
    fetched with `around` (see /accounts/{id}/messages) is not anchored
    at the newest edge, so it can also have more content in the other
    direction -- has_more_newer/prev_cursor continue NEWER from this
    page's own first (newest) row. An ordinary page never sets these,
    since it always starts at the newest edge already.
    """

    messages: list[MessageSummary]
    has_more: bool
    next_cursor: str | None = None
    has_more_newer: bool = False
    prev_cursor: str | None = None
    as_of: datetime | None = Field(
        default=None,
        description="The server's clock once the page was read: every message it "
        "could show was mirrored at or before this. What a bulk action over its "
        "conversation rows sends as expand_threads_through.",
    )


class MessageLocation(BaseModel):
    """Where a message is now -- see GET /messages/{id}/location."""

    id: uuid.UUID
    account_id: uuid.UUID
    folder_id: uuid.UUID
    thread_id: uuid.UUID


BodyAppearance = Literal["plain", "adaptive"]
"""How body_html is to be drawn. plain: as written, on a white canvas.
adaptive: every colour the sender declared is paired with a dark counterpart,
and the client chooses the scheme with one CSS variable, --mv-flow (light or
dark), on the element around the body."""


class MessageDetail(BaseModel):
    """Full message detail view."""

    id: uuid.UUID
    account_id: uuid.UUID
    folder_id: uuid.UUID
    thread_id: uuid.UUID
    subject: str | None = None
    from_addr: str | None = None
    to_addrs: Any | None = None
    received_at: datetime | None = None
    is_seen: bool = False
    is_flagged: bool = False
    is_answered: bool = False
    is_draft: bool = False
    snippet: str | None = None
    pending_sync: bool = False
    is_truncated: bool = False
    message_id: str | None = None
    cc_addrs: Any | None = None
    bcc_addrs: Any | None = None
    reply_to: str | None = None
    envelope_sender: str | None = Field(
        default=None,
        description="Bare address the message was sent from at the SMTP level (the "
        "Return-Path header), which can differ from from_addr. Null when unknown.",
    )
    in_reply_to: str | None = None
    references: list[str] | None = None
    body_text: str | None = None
    body_html: str | None = None
    body_appearance: BodyAppearance = Field(
        default="plain",
        description="The form body_html is in: as written (plain), or adaptive -- drawn "
        "light or dark by setting --mv-flow on its container. A request for adaptive is "
        "answered plain when the body could not be adapted, and always for plain text.",
    )
    size_bytes: int | None = None
    keywords: list[str] = Field(default_factory=list)
    has_blocked_images: bool = False
    images_allowed: bool = False
    created_at: datetime
    is_glacier: bool = Field(
        default=False,
        description="This message is in the account's glacier -- it no longer exists on "
        "the mail server and lives on only here.",
    )
    origin_folder_name: str | None = Field(
        default=None,
        description="Provenance for a glaciered message: the folder it was copied out of, "
        "by name. Null for an ordinary message.",
    )
    tags: list[TagResponse] = Field(default_factory=list)
    attachments: list[AttachmentSummary] = Field(default_factory=list)
    verdict: VerdictResponse | None = None

    model_config = {"from_attributes": True}


class ThreadResponse(BaseModel):
    """Every message in a conversation, across folders, ascending by date."""

    messages: list[MessageDetail]


class MessageQuoteResponse(BaseModel):
    """A message's body as HTML, shaped for local display in a reply or
    forward quote -- remote images are placeholder-rewritten and restored
    only if this message's sender is already allowlisted, the same rule
    the reading pane applies. create_outbox() restores whatever
    placeholder remains before the message actually leaves."""

    html: str


class MessageActionRequest(BaseModel):
    """Request to perform an action on a message."""

    action: Literal[
        "mark_read", "mark_unread", "flag", "unflag",
        "move", "archive", "trash", "expunge",
        "spam", "not_spam", "keyword_add", "keyword_remove",
    ] = Field(
        description="Action type",
    )
    target_folder_id: uuid.UUID | None = Field(
        default=None,
        description="Target folder UUID, required for the move action",
    )
    keyword: str | None = Field(
        default=None,
        description="Keyword value, required for keyword_add / keyword_remove",
    )
    idempotency_key: uuid.UUID | None = Field(
        default=None,
        description="A key the caller generates once per user action. A repeat "
        "carrying the same key -- a retry after a lost response -- is answered "
        "with the first request's response instead of acting again; while the "
        "first is still being applied it is answered 503 with Retry-After. A "
        "request that failed, or answered success=false, leaves the key unused. "
        "Reusing a key for a different request is refused with 409.",
    )
    expected_folder_id: uuid.UUID | None = Field(
        default=None,
        description="The folder the caller saw the message in. The action is "
        "applied only if the message is still there; otherwise nothing is "
        "written and the response says applied=false. For an action queued on "
        "a device and sent later, which must not undo what happened to the "
        "message meanwhile.",
    )
    confirm: bool = Field(
        default=False,
        description="Required for expunge on a message already in the glacier -- it is the "
        "only copy in existence. Ignored everywhere else.",
    )


class MessageActionResponse(BaseModel):
    """Response from a message action."""

    success: bool
    action: str
    message_id: uuid.UUID
    message: str | None = None
    applied: bool = Field(
        default=True,
        description="False when expected_folder_id no longer matched and "
        "nothing was written.",
    )
    folder_id: uuid.UUID | None = Field(
        default=None,
        description="The folder the message is in once the action is applied "
        "-- where an undo expects to find it.",
    )


# --- Bulk action schemas (client-held selection, server-side scope) ---


class BulkActionScope(BaseModel):
    """Server-resolved selection for 'select all matching' bulk actions."""

    folder_id: uuid.UUID
    filter: Literal["unread", "all"] | None = None
    exclude_ids: list[uuid.UUID] = Field(default_factory=list)
    exclude_thread_ids: list[uuid.UUID] = Field(
        default_factory=list,
        description="Conversations left out whole: no message of these "
        "thread_ids is acted on -- what unticking a row of a list grouped "
        "by conversation after 'select all' means.",
    )
    snapshot_at: datetime = Field(
        description=(
            "The instant the client minted this selection (from "
            "GET .../messages/selection). Required, not defaulted -- a "
            "missing value would silently mean 'everything, including "
            "whatever arrived since', which is exactly what this guards "
            "against. Only messages mirrored at or before this instant "
            "are in scope, so mail arriving after the user agreed to a "
            "count is never swept into a destructive action they never saw."
        ),
    )


class BulkActionRequest(BaseModel):
    """Request to apply one action to many messages, by id list or by scope."""

    action: Literal[
        "move", "mark_read", "mark_unread", "flag", "unflag",
        "archive", "trash", "expunge", "spam", "not_spam",
    ]
    target_folder_id: uuid.UUID | None = Field(
        default=None,
        description="Target folder UUID, required for the move action",
    )
    ids: list[uuid.UUID] | None = None
    scope: BulkActionScope | None = None
    expand_threads: bool = Field(
        default=False,
        description=(
            "Treat each id in `ids` as a conversation row: also act on every "
            "other message of its conversation sitting in the same folder, "
            "the way a list grouped by conversation shows them as one row. "
            "Ignored for expunge, whose confirmation names a count of rows "
            "the user saw."
        ),
    )
    confirm_message_count: int | None = Field(
        default=None,
        description=(
            "For a caller that showed the count to a user before this "
            "request was ever sent (an 'empty this folder' confirmation, "
            "for instance): repeat back the count that was confirmed. The "
            "request fails with a 409 naming the count actually resolved "
            "now if the two disagree, rather than acting on a number "
            "nobody agreed to. Omitted, no check runs -- most actions "
            "confirm nothing and have no count to repeat back."
        ),
    )
    confirm: bool = Field(
        default=False,
        description="Required for expunge on a message already in the glacier -- it is the "
        "only copy in existence. Ignored everywhere else, including an ordinary expunge.",
    )
    idempotency_key: uuid.UUID | None = Field(
        default=None,
        description="A key the caller generates once per user action. A repeat "
        "carrying the same key -- a retry after a lost response -- is answered "
        "with the first request's response instead of acting again; while the "
        "first is still being applied it is answered 503 with Retry-After. A "
        "request that failed, or answered success=false, leaves the key unused. "
        "Reusing a key for a different request is refused with 409.",
    )
    expected_folder_ids: dict[uuid.UUID, uuid.UUID] | None = Field(
        default=None,
        description="Per id in `ids`, the folder the caller saw it in. A "
        "message no longer live in its folder is left alone and listed in "
        "the response's skipped_ids. Ids not named here are not checked.",
    )
    expand_threads_through: datetime | None = Field(
        default=None,
        description="With expand_threads: only conversation members mirrored "
        "at or before this instant are included -- so a reply that arrived "
        "after the caller looked is not swept along when the request is sent "
        "late. Send the as_of of the list page the rows came from (the "
        "newest, for rows from several); a row's own mirrored_at is too early, "
        "since a conversation's older messages can be mirrored after its "
        "newest.",
    )

    @model_validator(mode="after")
    def _at_least_one_of_ids_or_scope(self) -> BulkActionRequest:
        """Reject a request naming neither selection mechanism.

        Both together is allowed and meaningful: a predicate scope ("select
        all in this folder") plus explicit ids added on top of it (a row
        outside the predicate the user ticked by hand -- new mail arriving
        after the snapshot, for instance). The two are unioned at
        resolution time, `scope` minus its own `exclude_ids` first.
        """
        if self.ids is None and self.scope is None:
            raise ValueError("At least one of 'ids' or 'scope' must be provided")
        return self

    @model_validator(mode="after")
    def _ids_and_exclude_ids_never_overlap(self) -> BulkActionRequest:
        """An id named as both included and excluded is a client bug, not a
        preference for either side to win silently."""
        if self.ids and self.scope and self.scope.exclude_ids:
            overlap = set(self.ids) & set(self.scope.exclude_ids)
            if overlap:
                raise ValueError(
                    f"ids and scope.exclude_ids both name: {sorted(str(i) for i in overlap)}"
                )
        return self


class BulkActionSource(BaseModel):
    """A message a bulk action acted on, and the folder it was in before."""

    id: uuid.UUID
    folder_id: uuid.UUID


class BulkActionResponse(BaseModel):
    """Result of a bulk action."""

    success: bool
    action: str
    affected_count: int
    errors: list[str] = Field(default_factory=list)
    sources: list[BulkActionSource] = Field(
        default_factory=list,
        description=(
            "With expand_threads: every message acted on and its folder "
            "before the action, so a caller can undo a move of messages it "
            "never listed itself. Empty otherwise."
        ),
    )
    target_folder_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "The folder a moving action (move, archive, trash, spam, not_spam) "
            "files messages into -- where an undo expects to find them."
        ),
    )
    skipped_ids: list[uuid.UUID] = Field(
        default_factory=list,
        description=(
            "Ids from `ids` that were not acted on: gone, or no longer in the "
            "folder expected_folder_ids named for them."
        ),
    )
    duplicate_count: int = Field(
        default=0,
        description=(
            "Of affected_count, how many were byte-identical to a message "
            "already in the glacier -- the server's duplicate copy was "
            "removed rather than a new one copied. Always 0 outside a bulk "
            "move into the glacier."
        ),
    )


class SelectionSnapshotResponse(BaseModel):
    """A minted 'select all matching' snapshot: an instant and a count that
    come from the same statement, so they can never disagree with each
    other. `snapshot_at` is what a following bulk-action's `scope` must
    carry back."""

    snapshot_at: datetime
    count: int


# --- Search schemas ---


SearchField = Literal["subject", "from", "to", "body"]

_CATCHING_UP = (
    "The search file does not hold everything yet, as after a longer outage: mail can be "
    "missing from the results, older mail first. A client says so beside them."
)


class SearchScope(BaseModel, extra="forbid"):
    """Which mail a search looks at. Asked for in a body and never in the
    address of a request, which proxies on the way write into their logs."""

    q: str = Field(min_length=1)
    account_id: uuid.UUID | None = None
    folder_ids: list[uuid.UUID] | None = Field(
        default=None, description="Restrict to these folders; omit for no restriction",
    )
    # Named apart from `before`, the place in a list: one bounds the search, the
    # other goes on with it.
    received_after: datetime | None = Field(
        default=None, description="Only messages received at or after this instant",
    )
    received_before: datetime | None = Field(
        default=None, description="Only messages received at or before this instant",
    )


class SearchRequest(SearchScope):
    """A text search."""

    fields: list[SearchField] | None = Field(
        default=None, description="Which parts to search; omit for all four",
    )
    is_seen: bool | None = Field(
        default=None, description="Only read (true) or only unread (false) messages",
    )
    before: uuid.UUID | None = Field(
        default=None, description="Cursor: `next_cursor` of the previous page",
    )
    limit: int = Field(default=50, ge=1, le=200)


class SemanticSearchRequest(SearchScope):
    """A search by meaning."""


class SearchResult(MessageSummary):
    """One search hit: MessageSummary's full shape (so a result carries
    the same row actions a mail-list row does -- flag, archive, spam,
    trash, not just read/flagged display) plus how the query matched it.

    Shared by both search endpoints: POST /api/search (match_tier
    meaningful -- search/words.py says what each value means) and POST
    /api/embeddings/search (match_tier always its default -- a semantic
    hit has no field-tier concept of its own; see SemanticSearchHit).
    """

    match_tier: int = 0


class SearchResponse(BaseModel):
    """Paginated fulltext search results, ranked by field tier then
    newest first."""

    results: list[SearchResult]
    has_more: bool
    next_cursor: str | None = None
    query: str
    total: int
    catching_up: bool = Field(default=False, description=_CATCHING_UP)


# --- Account schemas ---


class SyncStatusResponse(BaseModel):
    """Sync status for an account from PostIMAP's sync_state table."""

    account_id: uuid.UUID
    state: str
    state_error: str | None = None
    last_full_sync: datetime | None = None
    last_incr_sync: datetime | None = None
    sync_tier: str | None = None
    folders_synced: int = 0
    folders_total: int = 0
    messages_synced: int = 0
    error_count: int = 0
    last_error: str | None = None
    updated_at: datetime | None = None

    model_config = {"from_attributes": True}


class AccountResponse(BaseModel):
    """Account summary (passwords never exposed).

    Combines PostIMAP Account fields with MailVerdict AccountPrefs.
    """

    id: uuid.UUID
    name: str
    imap_host: str
    imap_port: int
    imap_user: str
    smtp_host: str | None = None
    smtp_port: int | None = None
    smtp_user: str | None = None
    is_active: bool = True
    state: str = "created"
    state_error: str | None = None
    capabilities: dict[str, Any] | None = None
    created_at: datetime
    updated_at: datetime
    # AccountPrefs fields (from account_prefs table)
    emoji: str | None = None
    spam_enabled: bool = False
    orders_enabled: bool = False
    folder_order: list[str] | None = None
    # NULL/omitted is off -- see AccountPrefs.trash_retention_days /
    # .junk_retention_days, independently configurable.
    trash_retention_days: int | None = None
    junk_retention_days: int | None = None
    glacier_enabled: bool = False
    glacier_folder_id: uuid.UUID | None = None
    glacier_auto_days: int | None = None
    glacier_sweep_last_refusal: str | None = Field(
        default=None,
        description=(
            "Why the automatic sweep's last tick considering this account skipped it, or "
            "null once a tick actually proceeds. Some reasons (auto-sweep not configured) "
            "are expected; others (an unacknowledged sync failure) never self-clear on "
            "their own until whatever caused them is fixed."
        ),
    )

    model_config = {"from_attributes": True}


class AccountCreateRequest(BaseModel):
    """Request to create an account."""

    name: str
    imap_host: str
    imap_port: int = 993
    imap_user: str
    imap_password: str | None = None
    smtp_host: str | None = None
    smtp_port: int | None = None
    smtp_user: str | None = None
    smtp_password: str | None = None
    is_active: bool = True
    # AccountPrefs fields
    emoji: str | None = None
    spam_enabled: bool = False
    orders_enabled: bool = False
    # Zero means every retention_entries row already stamped is overdue,
    # and a negative period puts the threshold in the future -- either
    # clears the whole folder on the very next sweep tick. ge=1 rejects
    # both here; a check constraint (see the retention_min_days
    # migration) holds the same floor in the database, since this is the
    # one thing standing between a typo'd setting and Trash or Junk being
    # destroyed on a schedule.
    trash_retention_days: int | None = Field(default=None, ge=1)
    junk_retention_days: int | None = Field(default=None, ge=1)


class AccountUpdateRequest(BaseModel):
    """
    Request to update an account.

    imap_host/imap_port are insert-only under PostIMAP's contract (its grant
    on `accounts` has no UPDATE on those columns) -- changing the IMAP host
    requires deleting and re-adding the account. imap_user is updatable on a
    PostIMAP that grants it; the request is refused with 501 on an older one.
    """

    name: str | None = None
    imap_user: str | None = Field(default=None, min_length=1)
    imap_password: str | None = None
    smtp_host: str | None = None
    smtp_port: int | None = None
    smtp_user: str | None = None
    smtp_password: str | None = None
    is_active: bool | None = None
    # AccountPrefs fields
    emoji: str | None = None
    spam_enabled: bool | None = None
    orders_enabled: bool | None = None
    # See AccountCreateRequest.trash_retention_days for why ge=1.
    trash_retention_days: int | None = Field(default=None, ge=1)
    junk_retention_days: int | None = Field(default=None, ge=1)
    glacier_enabled: bool | None = None
    # NULL turns the automatic sweep off; the switch alone (with no days
    # set) still gives a glacier that can be moved into by hand. Same
    # ge=1 reasoning as the two retention periods above.
    glacier_auto_days: int | None = Field(default=None, ge=1)


# --- Folder schemas ---


class FolderResponse(BaseModel):
    """Folder summary with message counts.

    Combines PostIMAP Folder fields with MailVerdict FolderPrefs.
    """

    id: uuid.UUID
    account_id: uuid.UUID
    imap_name: str
    display_name: str | None = None
    special_use: str | None = None
    mailbox_id: str | None = None
    initial_sync_done: bool = False
    kind: Literal["imap", "glacier"] = Field(
        default="imap",
        description="'glacier' for the one synthetic per-account folder representing the "
        "glacier; every real IMAP folder is 'imap'.",
    )
    # How many messages the folder held when its first sync began: the
    # denominator for total_count while that sync runs. Set with
    # initial_sync_done false means this folder is being synced now.
    backfill_total: int | None = None
    idle_requested: bool = False
    idle_status: str | None = None
    last_synced_at: datetime | None = None
    sync_error: str | None = None
    created_at: datetime | None = None
    unread_count: int = 0
    total_count: int = 0
    # FolderPrefs fields (from folder_prefs table)
    is_visible: bool = True
    # Every unified view this folder belongs to (unified_view_folders).
    unified_view_ids: list[uuid.UUID] = Field(default_factory=list)
    pipeline_enabled: bool = Field(
        default=True,
        description="Whether mail arriving in this folder is classified and embedded -- "
        "the folder's role and its own switch combined (pipeline/scope.py).",
    )

    model_config = {"from_attributes": True}


class FolderPrefsUpdate(BaseModel):
    """Partial update to a folder's preferences.

    Visibility, display name, unified view membership and special-use
    override are MailVerdict's own. real_time asks PostIMAP to hold an IMAP
    connection open for this folder so changes arrive in seconds rather
    than on the sync interval; it is the one PostIMAP-owned column a
    consumer may set.
    """

    is_visible: bool | None = None
    display_name: str | None = None
    # The complete set of unified views this folder belongs to -- replaces
    # whatever it belonged to before; an empty list removes it from all.
    unified_view_ids: list[uuid.UUID] | None = None
    # The folder's role (core/folder_roles.py ROLES), "none" for no role
    # even where the server flags one, null for the server's own; given to
    # this folder, it is taken from the account's other folders.
    special_use_override: str | None = None
    # false takes the folder out of the pipeline and the semantic index;
    # true or null returns the decision to the folder's role.
    pipeline_enabled: bool | None = None
    real_time: bool | None = None

    @field_validator("special_use_override")
    @classmethod
    def _known_role(cls, role: str | None) -> str | None:
        """A role of ROLES, "none" or null."""
        if role is not None and role != NO_ROLE and role not in ROLES:
            raise ValueError(f"must be one of {', '.join(ROLES)}, {NO_ROLE} or null")
        return role


class FolderCreateRequest(BaseModel):
    """Request to create a folder.

    IMAP has no parent concept -- parent_id, when given, names an existing
    folder of the same account and the full path is built by joining onto
    it with the account's separator; omitted, name is created top-level.
    """

    name: str
    parent_id: uuid.UUID | None = None


# --- Verdict schemas ---


class FeedbackRequest(BaseModel):
    """User spam feedback for a message."""

    is_spam: bool


class FeedbackResponse(BaseModel):
    """Response from spam feedback submission."""

    success: bool
    message_id: uuid.UUID
    is_spam: bool
    message: str | None = None


class SpamReviewItem(BaseModel):
    """A message whose latest verdict called it spam and has not been
    ruled on -- cross-account and cross-folder, since the review screen is
    a view over verdicts rather than a folder. Carries account_id since a
    row here can belong to any account, not just the one currently open."""

    message_id: uuid.UUID
    account_id: uuid.UUID
    folder_id: uuid.UUID
    is_junk: bool = Field(
        description="Whether folder_id's special_use is junk -- what the "
        "review screen uses to decide whether rejecting the verdict also "
        "moves the message back to the inbox.",
    )
    subject: str | None = None
    from_addr: str | None = None
    envelope_sender: str | None = Field(
        default=None,
        description="Bare address the message was sent from at the SMTP level (the "
        "Return-Path header), which can differ from from_addr. Null when unknown.",
    )
    received_at: datetime | None = None
    snippet: str | None = None
    verdict_id: uuid.UUID
    model_used: str | None = None
    reasoning: str | None = None
    verdict_created_at: datetime

    model_config = {"from_attributes": True}


class SpamReviewListResponse(BaseModel):
    """Paginated, newest-verdict-first."""

    items: list[SpamReviewItem]
    has_more: bool
    next_cursor: str | None = None


# --- Notification schemas ---


class NotificationResponse(BaseModel):
    """One sync_notifications row -- a write that never reached the server,
    or a mail that did not reach everybody."""

    id: int
    account_id: uuid.UUID
    action: str
    message_id: uuid.UUID | None
    folder_id: uuid.UUID | None
    outbox_id: uuid.UUID | None
    error: str | None
    error_class: str | None = None
    headline: str | None = Field(
        default=None,
        description="What to call it where 'failed' would be wrong: 'Sent, but not to "
        "x@example.com', 'May have been sent', 'Sent, but not filed in Sent'. Null for a "
        "write that did fail.",
    )
    detail: dict[str, Any] | None
    acknowledged_at: datetime | None
    reverted_at: datetime | None
    created_at: datetime


class NotificationCountResponse(BaseModel):
    """Unacknowledged count for an account -- what a bell badge renders."""

    unacknowledged: int


class AlertResponse(BaseModel):
    """One alerts row -- a delivered "something happened" record: a new
    message today, a calendar reminder in a later feature. Distinct from
    NotificationResponse above, which is PostIMAP's own durable record of
    a write that never reached the server; the two names are deliberately
    not interchangeable (see the architecture doc)."""

    id: uuid.UUID
    kind: str
    title: str | None
    body: str | None
    url: str | None
    account_id: uuid.UUID | None
    message_id: uuid.UUID | None
    folder_id: uuid.UUID | None
    delivered_at: datetime | None
    dismissed_at: datetime | None
    created_at: datetime

    model_config = {"from_attributes": True}


class AlertUnseenCountResponse(BaseModel):
    """Delivered, not-yet-dismissed alert count -- in total, and per kind,
    which is what the bell's badge is computed from."""

    unseen: int
    by_kind: dict[str, int]


class VapidPublicKeyResponse(BaseModel):
    """The applicationServerKey a browser passes to
    `PushManager.subscribe()`. `available` is false when no
    ENCRYPTION_KEY is configured -- the same condition that keeps a
    provider API key from being stored -- so the client can say why push
    is off rather than the subscribe attempt merely failing."""

    available: bool
    public_key: str | None


class PushSubscriptionKeys(BaseModel):
    """The two keys `PushManager.subscribe()`'s own JSON representation
    carries under `keys` -- see push_subscriptions' own docstring."""

    p256dh: str
    auth: str


def _known_zone(value: str | None) -> str | None:
    """Refuse a time zone this server cannot resolve."""
    if value is not None:
        ical.resolve_zone(value)
    return value


_TIME_ZONE_DESCRIPTION = (
    "The device's IANA time zone (e.g. Europe/Berlin); null or omitted leaves the stored zone "
    "alone. The zone a user's devices reported most recently as a change places all-day "
    "reminder times."
)


class PushSubscriptionCreate(BaseModel):
    """What a browser's `PushSubscription.toJSON()` provides, plus a
    label and the device's zone this application adds -- never the alert
    preferences, which start at their column defaults (every arrival
    folder, reminders and invitations off) and are changed afterward
    through PATCH."""

    endpoint: str
    keys: PushSubscriptionKeys
    label: str | None = None
    read_sync: bool = Field(
        default=False,
        description=(
            "True from an app that handles the silent `read-sync` message "
            '(`{"type": "read-sync", "resolved": [alert ids]}`); a browser leaves it false '
            "and is never sent one."
        ),
    )
    time_zone: str | None = Field(default=None, max_length=64, description=_TIME_ZONE_DESCRIPTION)

    _time_zone_is_known = field_validator("time_zone")(_known_zone)


class PushSubscriptionUpdate(BaseModel):
    """A device's own preferences. Every field defaults to leaving its
    column untouched -- the endpoint reads `model_fields_set` to tell a
    field the request body omitted from one explicitly sent as null
    (meaningful for alert_folder_ids: null means "every folder", not
    "leave alone"), and passes that through to
    PushSubscriptionRepository.update_prefs's own sentinel default."""

    alert_folder_ids: list[uuid.UUID] | None = None
    reminders_enabled: bool | None = Field(
        default=None, description="Whether this device is pushed `reminder` alerts",
    )
    invitations_enabled: bool | None = Field(
        default=None,
        description=(
            "Whether this device is pushed `invitation` alerts, which stand in for the mail "
            "alert of an invitation mail"
        ),
    )
    label: str | None = None
    # null or omitted leaves them untouched; [] unmutes every channel.
    muted_channels: list[PushChannel] | None = None
    time_zone: str | None = Field(default=None, max_length=64, description=_TIME_ZONE_DESCRIPTION)

    _time_zone_is_known = field_validator("time_zone")(_known_zone)


class PushSubscriptionResponse(BaseModel):
    """One registered device. The endpoint and keys, a native device's
    relay ticket and content key are never returned -- write-only through
    POST, the same discipline a provider API key follows
    (settings/credentials.py) -- since nothing here needs to read them
    back, and an endpoint is personal."""

    id: uuid.UUID
    transport: Literal["webpush", "native"]
    label: str | None
    alert_folder_ids: list[uuid.UUID] | None
    reminders_enabled: bool
    # Always filled; optional in the contract, so clients that predate it
    # keep decoding.
    invitations_enabled: bool = False
    muted_channels: list[str]
    time_zone: str | None = None
    created_at: datetime
    last_seen_at: datetime | None
    failed_at: datetime | None

    model_config = {"from_attributes": True}


class NativePushConfigResponse(BaseModel):
    """Whether a native app can register this server for push, and through
    which relays. `reason` says why not when `available` is false."""

    available: bool
    relay_urls: list[str]
    reason: str | None


class NativeSubscriptionCreate(BaseModel):
    """A native app registering, or refreshing, itself: the ticket its
    push relay issued for the device and the key the device decrypts
    notifications with, generated on the device. Both are stored encrypted
    and never returned. label, muted_channels and time_zone of null leave
    an already registered device's own values alone."""

    installation_id: uuid.UUID
    relay_url: str = Field(min_length=1, max_length=2048)
    ticket: str = Field(min_length=1, max_length=4096)
    content_key: str = Field(description="Standard base64 of exactly 32 random bytes")
    label: str | None = Field(default=None, max_length=200)
    muted_channels: list[PushChannel] | None = None
    time_zone: str | None = Field(default=None, max_length=64, description=_TIME_ZONE_DESCRIPTION)

    _time_zone_is_known = field_validator("time_zone")(_known_zone)

    @field_validator("content_key")
    @classmethod
    def _content_key_is_32_bytes(cls, value: str) -> str:
        """Refuse anything but base64 of a 32-byte key."""
        try:
            raw = base64.b64decode(value, validate=True)
        except ValueError as exc:
            raise ValueError("content_key is not base64") from exc
        if len(raw) != CONTENT_KEY_BYTES:
            raise ValueError(f"content_key must decode to {CONTENT_KEY_BYTES} bytes")
        return value

    def content_key_bytes(self) -> bytes:
        """The decoded content key."""
        return base64.b64decode(self.content_key)


class AlertLookupRequest(BaseModel):
    """Alert ids a device is still showing."""

    ids: list[uuid.UUID] = Field(max_length=200)


class AlertBadgeResponse(BaseModel):
    """The notification badge -- see alerts/badge.py for what it counts."""

    count: int


# --- Pipeline run schemas ---


class PipelineRunResponse(BaseModel):
    """One message's journey through the pipeline -- the "why did this
    message get that treatment" surface."""

    id: uuid.UUID
    account_id: uuid.UUID
    msg_key: str
    message_id: uuid.UUID | None
    origin: str
    apply: bool
    status: str
    skip_reason: str | None
    attempts: int
    pipeline_rev: int | None
    halted_at_stage: str | None
    failed_stage: str | None
    last_error: str | None
    trace: list[dict[str, Any]]
    model_calls: int
    started_at: datetime | None
    finished_at: datetime | None
    created_at: datetime


# --- Stats schemas ---


class WeeklyTrendPoint(BaseModel):
    """Weekly trend data point."""

    week_start: datetime
    total: int
    corrections: int
    accuracy: float


class AccountSyncStatus(BaseModel):
    """Per-account sync status."""

    account_id: uuid.UUID
    account_name: str
    last_synced_at: datetime | None = None
    folder_count: int = 0
    message_count: int = 0


class StatsResponse(BaseModel):
    """Dashboard statistics."""

    total_messages: int
    total_accounts: int
    spam_caught: int
    ham_count: int
    false_positives: int
    false_negatives: int
    fp_rate: float
    fn_rate: float
    accuracy: float
    weekly_trend: list[WeeklyTrendPoint]
    account_sync: list[AccountSyncStatus]


# --- Image exception schemas ---


class ImageExceptionCreate(BaseModel):
    """Request to create an image loading exception."""

    type: Literal["sender", "domain"]
    value: str


class ImageExceptionResponse(BaseModel):
    """Image loading exception detail."""

    id: uuid.UUID
    type: str
    value: str
    created_at: datetime

    model_config = {"from_attributes": True}


# --- Folder management schemas ---


class FolderOrderItem(BaseModel):
    """Folder in ordered list with metadata."""

    folder_id: uuid.UUID
    imap_name: str
    display_name: str | None = None
    special_use: str | None = None
    is_visible: bool = True
    pipeline_enabled: bool = True
    unread_count: int = 0
    total_count: int = 0
    kind: Literal["imap", "glacier"] = "imap"


class FolderOrderResponse(BaseModel):
    """Ordered folder list response."""

    folders: list[FolderOrderItem]


class FolderOrderUpdate(BaseModel):
    """Request to update folder display order."""

    order: list[uuid.UUID]


# --- Unified view schemas ---


class UnifiedFolderSource(BaseModel):
    """One member folder of a unified view."""

    account_id: uuid.UUID
    account_name: str
    account_emoji: str | None
    folder_id: uuid.UUID
    imap_name: str
    # The folder's effective special use (its override, else the server's).
    special_use: str | None = None


class UnifiedFolderResponse(BaseModel):
    """A unified view with its member folders (active accounts, undeleted
    folders only) and their summed counts. A view with no such member
    still appears, with an empty folders list."""

    id: uuid.UUID
    unified_name: str
    emoji: str | None = None
    folders: list[UnifiedFolderSource]
    unread_count: int
    total_count: int


class UnifiedViewCreate(BaseModel):
    """Request to create a unified view."""

    name: str = Field(min_length=1, max_length=255)
    emoji: str | None = Field(default=None, max_length=16)


class UnifiedViewUpdate(BaseModel):
    """Partial update to a unified view. An explicit null emoji clears it."""

    name: str | None = Field(default=None, min_length=1, max_length=255)
    emoji: str | None = Field(default=None, max_length=16)


class UnifiedViewResponse(BaseModel):
    """A unified view's own fields, as written."""

    id: uuid.UUID
    name: str
    emoji: str | None = None
    position: int


class EmojiUpdate(BaseModel):
    """Request to set an account emoji."""

    emoji: str | None = Field(
        default=None,
        max_length=10,
        description="Emoji character(s) for account identification",
    )


class UnifiedFolderOrderResponse(BaseModel):
    """Unified folder display order."""

    order: list[str]


class UnifiedFolderOrderUpdate(BaseModel):
    """Request to save unified folder display order."""

    order: list[str]


# --- Account order schemas ---


class AccountOrderResponse(BaseModel):
    """Account display order."""

    order: list[uuid.UUID]


class AccountOrderUpdate(BaseModel):
    """Request to save account display order."""

    order: list[uuid.UUID]


# --- Identity schemas ---


class IdentityCreate(BaseModel):
    """Request to create an identity -- an address its account may send as.

    The wire field is `address`, matching the UI's Identity type
    (ui/src/types/api.ts) rather than the `email` column name Identity
    carries at the database layer (database/models.py).
    """

    account_id: uuid.UUID
    address: str
    display_name: str | None = None
    is_default: bool = Field(
        default=False,
        description="An account's first identity is always made the default "
        "regardless of this field. A later identity requesting it takes over "
        "from whichever identity holds it now.",
    )


class IdentityUpdate(BaseModel):
    """Fields to change on an identity; omitted fields are left as-is."""

    address: str | None = None
    display_name: str | None = None
    is_default: bool | None = Field(
        default=None,
        description="Setting this false on the current default is refused -- "
        "set another identity as default instead, which unsets this one as "
        "a side effect.",
    )


class IdentityResponse(BaseModel):
    """One address an account may send as."""

    id: uuid.UUID
    account_id: uuid.UUID
    address: str
    display_name: str | None = None
    is_default: bool
    created_at: datetime


# --- Outbox schemas (send / draft) ---


class OutboxCreateRequest(BaseModel):
    """Request to send a message or save a draft.

    Field names follow the UI's wire shape (to/cc/bcc), not the DB column
    names (to_addrs/cc_addrs/bcc_addrs) -- the outbox insert helper maps
    between the two.
    """

    account_id: uuid.UUID
    kind: Literal["send", "draft"]
    to: list[str] = Field(default_factory=list)
    cc: list[str] | None = None
    bcc: list[str] | None = None
    subject: str | None = None
    body_text: str | None = None
    body_html: str | None = None
    in_reply_to: str | None = None
    references: list[str] | None = None
    identity_id: uuid.UUID | None = Field(
        default=None,
        description="The identity to send as. Falls back to the account's "
        "default identity, or accounts.imap_user if it has none at all.",
    )
    replaces_message_id: uuid.UUID | None = Field(
        default=None,
        description="The messages.id of a draft this row replaces -- editing "
        "or sending a draft leaves no duplicate behind. Requires PostIMAP "
        "service_version >= 1.4.0.",
    )
    inline_attachment_content_ids: list[str | None] | None = Field(
        default=None,
        description="Aligned 1:1 with the uploaded 'attachments' files: null "
        "for an ordinary attachment, or the content id a matching "
        "cid:<value> reference inside body_html resolves to for an inline "
        "image. Omitted or shorter than 'attachments' treats the missing "
        "entries as null.",
    )
    idempotency_key: uuid.UUID | None = Field(
        default=None,
        description="A key the caller generates once per composed message. A "
        "repeat of a request carrying the same key returns the row the first "
        "one created instead of creating a second, and `repeated` says whether that row holds "
        "the same mail; reusing it for a different "
        "kind is refused with 409.",
    )


class OutboxAttachmentSummary(BaseModel):
    """Attachment metadata for an outbox row (no data)."""

    id: uuid.UUID
    filename: str | None = None
    content_type: str | None = None
    size_bytes: int | None = None

    model_config = {"from_attributes": True}


class OutboxResponse(BaseModel):
    """Send/draft composition status."""

    id: uuid.UUID
    account_id: uuid.UUID
    kind: str
    status: str
    from_addr: str | None = Field(
        default=None,
        description="The address this row was actually written with. None "
        "means the identity resolution found no override -- PostIMAP falls "
        "back to accounts.imap_user.",
    )
    to: list[str] = Field(default_factory=list)
    cc: list[str] | None = None
    bcc: list[str] | None = None
    subject: str | None = None
    error: str | None = None
    error_class: str | None = Field(
        default=None,
        description="What kind of failure `error` is. `unconfirmed` on a dead row: the "
        "connection was lost at the moment the mail server took the message, so it may have "
        "been sent, and it is not sent again by itself.",
    )
    headline: str | None = Field(
        default=None,
        description="What to call the outcome where 'failed' would be wrong: 'May have been "
        "sent'. Null otherwise.",
    )
    repeated: Literal["same", "different"] | None = Field(
        default=None,
        description="Set where this answers a request whose idempotency_key was used before, "
        "which creates nothing: `same` if this is the mail that request carries, `different` "
        "if its recipients, text or files were changed since, and the changes are nowhere on "
        "the server.",
    )
    attachments: list[OutboxAttachmentSummary] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class PendingSendAttachmentSummary(BaseModel):
    """A staged send's attachment, without its bytes -- fetched separately
    at GET /outbox/pending/{id}/attachments/{attachment_id}. content_id is
    set for a pasted image the body references as `cid:<content_id>`."""

    id: uuid.UUID
    filename: str | None = None
    content_type: str | None = None
    size_bytes: int | None = None
    content_id: str | None = None


class PendingSendResponse(BaseModel):
    """A send held in MailVerdict's own staging table for its undo window.

    Not an outbox row -- inserting into outbox is irreversible, so a send
    with a nonzero undo window is held here first and moved into outbox
    only once send_after passes uncancelled. See outbox/pending.py.

    Carries everything Undo needs to reopen a composer with what was
    written -- the pending row is the one durable copy of it between
    pressing Send and the window passing. Attachments included, pasted
    images among them.
    """

    id: uuid.UUID
    account_id: uuid.UUID
    send_after: datetime
    created_at: datetime
    from_addr: str | None = None
    to: list[str] = Field(default_factory=list)
    cc: list[str] | None = None
    bcc: list[str] | None = None
    subject: str | None = None
    body_text: str | None = None
    body_html: str | None = None
    in_reply_to: str | None = None
    references: list[str] | None = None
    replaces_message_id: uuid.UUID | None = None
    cancelled_at: datetime | None = Field(
        default=None,
        description="When it was taken back. Only the answer to a repeated request can carry "
        "one: nothing was sent.",
    )
    repeated: Literal["same", "different"] | None = Field(
        default=None,
        description="Set where this answers a request whose idempotency_key was used before, "
        "which creates nothing: `same` if this is the mail that request carries, `different` "
        "if its recipients, text or files were changed since, and the changes are nowhere on "
        "the server.",
    )
    attachments: list[PendingSendAttachmentSummary] = Field(default_factory=list)

    model_config = {"from_attributes": True}


class UnsentMessageResponse(BaseModel):
    """A message that was given up, with everything needed to open it in a
    composer again. Its files are listed as a staged send's are and fetched at
    GET /outbox/{outbox_id}/attachments/{attachment_id}."""

    id: uuid.UUID
    account_id: uuid.UUID
    kind: str
    may_have_been_sent: bool = Field(
        description="The connection was lost at the moment the mail server took the message. "
        "A client asks before it sends such a message again: the recipients may have it.",
    )
    from_addr: str | None = None
    to: list[str] = Field(default_factory=list)
    cc: list[str] | None = None
    bcc: list[str] | None = None
    subject: str | None = None
    body_text: str | None = None
    body_html: str | None = None
    in_reply_to: str | None = None
    references: list[str] | None = None
    replaces_message_id: uuid.UUID | None = None
    attachments: list[PendingSendAttachmentSummary] = Field(default_factory=list)


# --- Queue schemas ---


class CircuitStatusResponse(BaseModel):
    """A circuit breaker's current health."""

    state: str
    reason: str | None = None
    since: datetime | None = None
    retry_after: datetime | None = None


class QueueConcurrency(BaseModel):
    """A queue's worker count: what it's set to, what's actually running, and the ceiling."""

    target: int
    actual: int
    max_allowed: int


class QueueResponse(BaseModel):
    """One named queue's full state."""

    name: str
    state: str
    concurrency: QueueConcurrency
    depth: dict[str, int]
    circuit: CircuitStatusResponse


class QueuePatchRequest(BaseModel):
    """Fields to change on a queue; omitted fields are left as-is."""

    state: Literal["running", "paused"] | None = None
    concurrency: int | None = Field(default=None, ge=0)
    # Forces the queue's circuit breaker closed immediately, rather than
    # waiting for its own probe schedule -- the manual recovery path right
    # after a missing or rejected credential has just been fixed.
    reset_circuit: bool = False


# --- Semantic layer schemas ---


class EmbeddingStatusResponse(BaseModel):
    """Coverage snapshot for one embedding model.

    encoded/pending/failed/skipped are message_embeddings row counts by
    status; a failed row is retried automatically, a skipped one has been
    given up on and no longer counts as failed.
    reachable/unreachable/shadowed further split "done": reachable is a
    done row whose message_id join hint resolves to a live, non-expunged
    message (what semantic search can actually return); unreachable is a
    done row whose hint is dead; shadowed is an in-scope message with no
    embedding of its own because a sibling sharing its Message-ID header
    already holds one (see embeddings/repository.py's status()).
    coverage is reachable/in_scope, not encoded/in_scope -- a drift shows
    up here as coverage below 1.0 instead of as an empty search. It never
    reaches exactly 1.0 in a real mailbox (a message can permanently fail
    to embed), so it is not what gates a migration's cutover -- see
    outstanding/cutover_ready/cutover_blocked_reason for that.

    active is whether this model is the one currently serving search and
    the classify stage's neighbour hints (embeddings/provider.py's
    resolve_active_embedding_model) -- distinct from being the configured
    `semantic.model`, which can be a migration still in flight. outstanding
    is in-scope messages with no terminal (or in-progress) accounting yet
    under this model at all (EmbeddingStatus.outstanding). cutover_ready
    and cutover_blocked_reason are only meaningful, and only populated,
    when queried for a model that is not (yet) active -- see
    EmbeddingRepository.cutover_readiness for the predicate.
    """

    model: str
    in_scope: int
    encoded: int
    pending: int
    failed: int
    skipped: int
    reachable: int
    unreachable: int
    shadowed: int
    coverage: float
    active: bool
    outstanding: int
    cutover_ready: bool | None = None
    cutover_blocked_reason: str | None = None


class SemanticSearchHit(SearchResult):
    """A semantic hit: 1 for a likely match, 2 for a less likely one."""

    tier: Literal[1, 2]


class SemanticSearchResponse(BaseModel):
    """Semantic search results: tier 1 then tier 2, each newest first.
    Single-page: the tiering (see embeddings/search.py) bounds the result
    set naturally, so there is no further page to fetch."""

    results: list[SemanticSearchHit]
    query: str
    model: str
    catching_up: bool = Field(default=False, description=_CATCHING_UP)


# --- Pipeline configuration schemas ---


class StageOut(BaseModel):
    """One stage as stored in a pipeline revision."""

    stage_id: str
    type: str
    name: str
    config: dict[str, Any]
    enabled: bool
    halt: bool
    accounts: list[uuid.UUID] | None = None


class PipelineHealthEntryOut(BaseModel):
    """One folder reference's resolution against one account."""

    stage_id: str
    account_id: uuid.UUID
    reference: str
    ok: bool
    detail: str | None = None


class PipelineDocumentOut(BaseModel):
    """The current pipeline definition, with its live resolution state."""

    revision: int
    enabled: bool
    stages: list[StageOut]
    warnings: list[PipelineHealthEntryOut]


class PipelineWriteRequest(BaseModel):
    """Replace the whole pipeline document.

    base_revision makes the write optimistic: omit it to overwrite
    unconditionally, or supply the revision this edit was based on to get
    a 409 instead of silently clobbering a concurrent writer.

    Omitting `stages` keeps the current rules, so a request carrying only
    `enabled` pauses or resumes them; `"stages": []` is the way to empty
    the list.
    """

    base_revision: int | None = None
    enabled: bool = True
    stages: list[dict[str, Any]] | None = None


class StageCreateRequest(BaseModel):
    """Add one stage to the current pipeline definition."""

    stage_id: str
    type: str
    name: str | None = None
    config: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True
    halt: bool = False
    accounts: list[uuid.UUID] | None = None
    position: int | None = None  # None appends
    base_revision: int | None = None


class StageUpdateRequest(BaseModel):
    """Partial update to one existing stage; omitted fields are unchanged."""

    name: str | None = None
    config: dict[str, Any] | None = None
    enabled: bool | None = None
    halt: bool | None = None
    accounts: list[uuid.UUID] | None = None
    base_revision: int | None = None


class StageReorderRequest(BaseModel):
    """The full, new stage order -- must be a permutation of every
    existing stage_id, not a partial list."""

    order: list[str]
    base_revision: int | None = None


class StageTypeOut(BaseModel):
    """One registered stage type: what it can be configured with."""

    type: str
    runs_on: list[str]
    schema_: dict[str, Any] = Field(alias="schema")

    model_config = {"populate_by_name": True}


class PipelineRevisionSummary(BaseModel):
    """One revision's metadata, without its document -- the history list."""

    revision: int
    note: str | None
    created_at: datetime


class PipelineTestRequest(BaseModel):
    """Dry-run the pipeline (or one stage) against an existing message."""

    message_id: uuid.UUID
    origin: Literal["live", "historical"] = "live"


class PipelineTestResponse(BaseModel):
    """A dry run's outcome: status and the full trace, nothing applied."""

    status: str
    skip_reason: str | None = None
    trace: list[dict[str, Any]]


class DiffSegment(BaseModel):
    """Part of a diff line; `changed` marks the characters that differ from
    the line it replaces or is replaced by."""

    text: str
    changed: bool


class DiffRow(BaseModel):
    """One row of a line diff. A `gap` row stands for `skipped` unchanged
    lines and has no segments."""

    op: Literal["context", "added", "removed", "gap"]
    segments: list[DiffSegment]
    skipped: int = 0


# --- DAV account schemas ---

DavAccountState = Literal["created", "syncing", "active", "locked", "error", "disabled"]
DavStateProblem = Literal["sign_in_refused", "account_not_found", "unreachable", "unknown"]


class DavCollectionSummary(BaseModel):
    """One calendar or address book, as it appears nested under its DAV account."""

    id: uuid.UUID
    kind: Literal["calendar", "addressbook"]
    display_name: str | None
    sync_tier: str | None
    initial_sync_done: bool
    total_count: int
    backfill_total: int | None
    last_synced_at: datetime | None


class DavAccountResponse(BaseModel):
    """A CalDAV/CardDAV server account -- see postimap/contract.py's
    MIN_DAV_SERVICE_VERSION."""

    id: uuid.UUID
    name: str
    discovery_url: str
    username: str
    is_active: bool
    state: DavAccountState
    state_error: str | None
    state_problem: DavStateProblem | None = Field(
        description=(
            "What went wrong, as the kind of failure the sync names; null "
            "unless `state` is error"
        ),
    )
    last_polled_at: datetime | None
    collections: list[DavCollectionSummary]
    created_at: datetime
    updated_at: datetime


class DavAccountCreateRequest(BaseModel):
    name: str
    discovery_url: str
    username: str
    password: str


class DavAccountUpdateRequest(BaseModel):
    name: str | None = None
    password: str | None = None
    is_active: bool | None = None


# --- Calendar and address book schemas ---

CalendarIntakeState = Literal["none", "import", "import_and_link"]


class CalendarResponse(BaseModel):
    """A calendar (a dav_collections row of kind='calendar') merged with
    its calendar_prefs -- one document per calendar, so the UI never
    reconciles two sources for one fact."""

    id: uuid.UUID
    dav_account_id: uuid.UUID
    dav_account_name: str
    display_name: str
    color: str
    color_override: str | None
    is_visible: bool
    is_enabled: bool
    read_only: bool
    identity_id: uuid.UUID | None
    intake: CalendarIntakeState
    supported_components: list[str]
    # Whether the collection can hold an event at all, decided once on
    # the server rather than by each surface reading the component list
    # and reaching its own conclusion about an empty one.
    holds_events: bool
    sync_error: str | None
    initial_sync_done: bool
    total_count: int
    # The raw per-calendar override -- NULL means inherit the global
    # setting, the same way is_enabled's own NULL means nobody decided.
    default_reminder_minutes: int | None
    reminders_enabled: bool | None
    # What a freshly created event on this calendar should actually
    # pre-fill with, resolve_default_reminder() already applied -- never
    # None-means-inherit here, since there is nothing left to inherit
    # from once this is computed.
    resolved_default_reminder_minutes: int | None
    # "Reminders from this calendar": whether its events remind the person
    # at all, on every device, calendar_notifies() already applied.
    notify_reminders: bool


class CalendarCreateRequest(BaseModel):
    dav_account_id: uuid.UUID
    display_name: str
    color: str | None = Field(default=None, pattern="^#[0-9A-Fa-f]{3,8}$")


class CalendarUpdateRequest(BaseModel):
    display_name: str | None = None
    color_override: str | None = Field(default=None, pattern="^#[0-9A-Fa-f]{3,8}$")
    is_visible: bool | None = None
    is_enabled: bool | None = None
    identity_id: uuid.UUID | None = None
    intake: CalendarIntakeState | None = None
    default_reminder_minutes: int | None = None
    reminders_enabled: bool | None = None
    # null puts the calendar back on its default (on unless read-only).
    notify_reminders: bool | None = None


class AddressbookSummaryResponse(BaseModel):
    id: uuid.UUID
    dav_account_id: uuid.UUID
    dav_account_name: str
    display_name: str
    read_only: bool
    total_count: int


class AddressbookCreateRequest(BaseModel):
    dav_account_id: uuid.UUID
    display_name: str


# --- Event and invitation schemas ---

Partstat = Literal["needs-action", "accepted", "declined", "tentative"]
AttendeeRole = Literal["chair", "req-participant", "opt-participant", "non-participant"]
EventStatus = Literal["confirmed", "tentative", "cancelled"]
RecurrenceScope = Literal["this", "following", "all"]
EventTransparency = Literal["opaque", "transparent"]


class EventAttendeeOut(BaseModel):
    email: str
    cn: str | None
    partstat: Partstat
    role: AttendeeRole


class EventOrganizerOut(BaseModel):
    email: str
    cn: str | None


class OwnReplyOut(BaseModel):
    """The last outbox row this identity's respond produced for this
    object -- null until an RSVP has ever been sent."""

    partstat: Partstat
    outbox_id: uuid.UUID
    outbox_status: str
    error: str | None
    updated_at: datetime


class EventReminder(BaseModel):
    """One DISPLAY alarm -- exactly one of the two is set. offset_minutes
    keeps iCalendar's own sign convention (negative = before the start,
    positive = after) rather than inventing "minutes before"; a positive
    offset is a legitimate after-the-start reminder. The same shape both
    ways: a reminder read back is exactly what a client would send to
    recreate it.

    Read back, each also carries the firing this occurrence gives it
    (calendar/reminders.py has the recipe): `id` names one firing --
    `mvr-<32 hex>@YYYYMMDDTHHMMSSZ` -- and changes when the event moves;
    `fires_at` is when, in UTC. Both are null where the reminder does not
    fire on this instance (an absolute reminder on another occurrence of
    its series, or a series' master read as a whole). They are read-only:
    sent back on a write, they are ignored."""

    offset_minutes: int | None = None
    at: datetime | None = None
    id: str | None = None
    fires_at: datetime | None = None

    @model_validator(mode="after")
    def _exactly_one_of_offset_or_at(self) -> EventReminder:
        if (self.offset_minutes is None) == (self.at is None):
            raise ValueError("Exactly one of 'offset_minutes' or 'at' must be set")
        return self


class EventMailOut(BaseModel):
    """Who a write mailed, by kind of mail, as addresses. Empty lists when
    it mailed nobody: notify was false, there were no guests, or the
    change was only the person's own (reminders, Busy/Free, calendar)."""

    invited: list[str]
    updated: list[str]
    cancelled: list[str]


class EventOverlapOut(BaseModel):
    """One event an invitation overlaps (calendar/overlaps.py has the rule)."""

    object_id: uuid.UUID
    recurrence_id: str | None
    summary: str
    start: datetime
    end: datetime
    calendar_id: uuid.UUID


class EventInstanceOut(BaseModel):
    object_id: uuid.UUID
    recurrence_id: str | None
    calendar_id: uuid.UUID
    uid: str
    summary: str
    dtstart: datetime
    dtend: datetime
    tz: str | None
    all_day: bool
    location: str | None
    description: str | None
    status: EventStatus
    sequence: int
    rrule: str | None
    organizer: EventOrganizerOut | None
    attendees: list[EventAttendeeOut]
    partstat: Partstat | None
    is_recurring: bool
    is_exception: bool
    pending: bool
    sync_error: str | None
    own_reply: OwnReplyOut | None
    source_message_id: uuid.UUID | None
    read_only: bool
    reminders: list[EventReminder]
    transparency: EventTransparency
    # The event's own link (the iCalendar URL property), only when it is
    # an http or https address.
    url: str | None = None
    # Whether this occurrence reminds the person at all
    # (calendar/reminders.py's reminds()).
    reminds: bool = False
    # A change or cancellation of this occurrence the organizer sent by
    # mail, held until the person confirms it (calendar/reminders.py's
    # held_change()); null when there is none. A held cancellation does not
    # remind; a held change reminds at the time stored.
    held_change: Literal["change", "cancellation"] | None = None
    # Set on the answer of a create, an edit or a revert: who it mailed.
    # Null on every read.
    mailed: EventMailOut | None = None
    # What this occurrence overlaps, the first three, when the person's own
    # answer on it is still open (needs-action or tentative); null otherwise.
    overlaps: list[EventOverlapOut] | None = None


# An event's link, written: an http or https address without whitespace.
_EVENT_URL_PATTERN = r"^https?://\S+$"


class EventAttendeeIn(BaseModel):
    email: str
    cn: str | None = None


class EventCreateRequest(BaseModel):
    calendar_id: uuid.UUID
    # A client's own stable identifier for the event (the iCalendar UID),
    # making the create idempotent per calendar: asking again with the same
    # uid returns the event already there, changed or not, instead of
    # creating a second one. Without it a fresh uid is generated.
    uid: str | None = Field(
        default=None, min_length=1, max_length=200, pattern=r"^[A-Za-z0-9._@:+=-]+$",
    )
    summary: str
    dtstart: datetime
    dtend: datetime
    tz: str | None = None
    all_day: bool = False
    location: str | None = None
    description: str | None = None
    rrule: str | None = None
    attendees: list[EventAttendeeIn] | None = None
    # None means none, the same as an empty list -- there is no "leave
    # unset" reading on a create, unlike the update request below.
    reminders: list[EventReminder] | None = None
    transparency: EventTransparency | None = None
    url: str | None = Field(default=None, max_length=2048, pattern=_EVENT_URL_PATTERN)
    # The mail this event is made from (a message id in one of the
    # caller's mail accounts); read back as source_message_id.
    source_message_id: uuid.UUID | None = None
    # False stores the guests and mails them no invitation.
    notify: bool = True


class EventUpdateRequest(BaseModel):
    calendar_id: uuid.UUID | None = None
    summary: str | None = None
    dtstart: datetime | None = None
    dtend: datetime | None = None
    tz: str | None = None
    all_day: bool | None = None
    location: str | None = None
    description: str | None = None
    rrule: str | None = None
    # The whole guest list, for the whole series: None means unchanged,
    # an empty list removes every guest. Only the organizer may send it.
    attendees: list[EventAttendeeIn] | None = None
    scope: RecurrenceScope | None = None
    recurrence_id: str | None = None
    # A whole-list replace, never a per-alarm patch -- None means
    # unchanged, an empty list means "remove every reminder".
    reminders: list[EventReminder] | None = None
    transparency: EventTransparency | None = None
    # None means unchanged, "" removes the link.
    url: str | None = Field(default=None, max_length=2048, pattern=rf"^$|{_EVENT_URL_PATTERN}")
    # False stores the change and mails the guests nothing.
    notify: bool = True


class EventDeleteRequest(BaseModel):
    scope: RecurrenceScope | None = None
    recurrence_id: str | None = None
    # False deletes without mailing the guests a cancellation.
    notify: bool = True


class EventDeleteResponse(BaseModel):
    """The answer of a delete: who it mailed a cancellation to."""

    mailed: EventMailOut


class EventRevertRequest(BaseModel):
    # False reverts without mailing the guests an update.
    notify: bool = True


class EventListResponse(BaseModel):
    events: list[EventInstanceOut]
    # True when the shared expansion budget ran out before every visible
    # calendar's objects could be walked -- events is then a false empty
    # or partial result, not an honest "nothing this month".
    truncated: bool = False
    # What `GET /calendar/events/changes` takes to report every change from
    # the moment this list was read.
    sync_token: str | None = None


EventSearchField = Literal["title", "place", "notes", "guest", "organizer"]


class EventSearchMatchOut(BaseModel):
    """Where a search matched: the field, and the text a result shows for
    it -- the title or place itself, the notes around the match with "…"
    where they go on, a guest or the organizer as "Name <address>" (the
    address alone without a name)."""

    field: EventSearchField
    text: str


class EventSearchHitOut(BaseModel):
    """One event a search found. A series is one hit: the occurrence shown
    is its next one not yet over, or its last when none is left (or the
    occurrence a match was found in, when only that one matched), with its
    repeat rule and no count of further occurrences. `recurrence_id` names
    that occurrence for `GET /calendar/events/{object_id}`; null for an
    event that does not repeat."""

    object_id: uuid.UUID
    recurrence_id: str | None
    calendar_id: uuid.UUID
    uid: str
    summary: str
    dtstart: datetime
    dtend: datetime
    tz: str | None
    all_day: bool
    location: str | None
    status: EventStatus
    rrule: str | None
    is_recurring: bool
    organizer: EventOrganizerOut | None
    # The calendar's own address's answer on this occurrence, null when it
    # is not a guest.
    partstat: Partstat | None
    # Not yet over: listed under Upcoming. False: under Past.
    upcoming: bool
    # The calendar is hidden (its circle off); its events are still found.
    calendar_hidden: bool
    match: EventSearchMatchOut


class EventSearchResponse(BaseModel):
    """Hits in the order a result list shows them: upcoming ones, nearest
    first, then past ones, newest first. `next_cursor` reads on; null on
    the last page. `truncated` is true when the search ran out of time
    before reading every candidate, so a hit may be missing."""

    hits: list[EventSearchHitOut]
    next_cursor: str | None = None
    truncated: bool = False


class EventChangeOut(BaseModel):
    """An event added, edited or moved between calendars since a sync
    token, with the time its occurrences span, so a client re-reads only
    the days it touches: `start` / `end` for an event that does not repeat
    (an all-day one's as days, midnight UTC), both null for a series --
    whose occurrences can fall anywhere -- and for an event whose time is
    not known yet. A client also re-reads wherever it held the event
    before."""

    object_id: uuid.UUID
    calendar_id: uuid.UUID
    uid: str | None
    recurring: bool
    all_day: bool
    start: datetime | None
    end: datetime | None


class EventChangesResponse(BaseModel):
    """What changed among events since a sync token, in every calendar the
    event list covers: `changed`; `removed`, the ids of events deleted or
    moved to a calendar the list does not cover (a disabled one);
    `calendar_ids`, every calendar the list covers now -- a client drops
    what it holds of any other, and reads a calendar it did not hold
    whole; and the token for the next call. A change near a token's moment
    can come again in the next answer; applying it twice changes nothing."""

    changed: list[EventChangeOut]
    removed: list[uuid.UUID]
    calendar_ids: list[uuid.UUID]
    sync_token: str


class RespondRequest(BaseModel):
    identity_id: uuid.UUID
    partstat: Literal["accepted", "declined", "tentative"]
    comment: str | None = None
    recurrence_id: str | None = None
    # False records the answer in the calendar without mailing the organizer.
    send_reply: bool = True
    # The person's own reminders for what they answer (the occurrence, or
    # the series), stored on their copy and never mailed: None leaves them
    # as they are, a list replaces them, an empty list removes them.
    reminders: list[EventReminder] | None = None


# "ignored" -- a CANCEL or REPLY naming a UID this application never held:
# calendar_intake still gets a row (the never-twice gate), but there is
# nothing to show or act on. The UI's own InvitationStatus type does not
# carry this value; every one of its status checks is an equality
# comparison, not an exhaustive switch, so a message in this state simply
# renders its header and nothing below it rather than failing to render.
#
# "unauthorized" -- a REPLY naming a UID this application does hold,
# whose replying ATTENDEE does not match the message's own sender. Left
# unapplied; the object_id/calendar_id still name what it claims to be
# about, so a person can go look. Nothing else produces this status: a
# REQUEST/CANCEL against an existing object is never applied
# automatically regardless of who it claims to be from (see
# "pending_review" below), so there is nothing for that case to be
# unauthorized *instead of*.
#
# "pending_review" -- a REQUEST or CANCEL naming a UID this application
# already holds. Deliberately never auto-applied, whoever it claims to
# be from: the same `.ics` that hands a forger the UID hands them the
# ORGANIZER address too, so authenticating that address only raises the
# price of forging a change, it does not stop one. A person confirms it
# instead, via POST .../import -- see that endpoint's own docstring for
# what confirming actually does.
#
# "pending" -- calendar/intake.py wrote the never-classify-twice gate row
# before attempting the object write it describes, and the process did
# not get as far as promoting it -- momentary in the ordinary case (the
# listener retries it), like "ignored" not carried by the UI's own type,
# so a message caught mid-write simply renders nothing below its header
# rather than a status the UI does not otherwise show.
InvitationStatus = Literal[
    "imported", "updated", "unlinked", "cancelled", "ignored_stale", "failed", "ignored",
    "unauthorized", "pending", "pending_review",
]


class InvitationResponse(BaseModel):
    message_id: uuid.UUID
    method: Literal["REQUEST", "REPLY", "CANCEL", "COUNTER"]
    status: InvitationStatus
    uid: str
    summary: str
    dtstart: datetime
    dtend: datetime
    all_day: bool
    location: str | None
    organizer: EventOrganizerOut | None
    attendees: list[EventAttendeeOut]
    own_address: str | None
    sequence: int
    calendar_id: uuid.UUID | None
    calendar_name: str | None
    object_id: uuid.UUID | None
    error: str | None
    own_reply: OwnReplyOut | None
    # The message's own envelope sender -- shown next to `organizer` on a
    # `pending_review` card so a forged ORGANIZER line is obvious at a
    # glance, with no header authentication of any kind: the address the
    # mail actually came from rarely matches an invitation service's own
    # organizer field, so this is a hint for a person to judge, not a
    # check the backend enforces.
    from_addr: str | None
    # What the invited time overlaps (its next occurrence, for a series),
    # the first three; null for a mail that is not a REQUEST.
    overlaps: list[EventOverlapOut] | None = None


class ImportInvitationRequest(BaseModel):
    # Unset when confirming a pending_review REQUEST/CANCEL against an
    # object that already exists -- POST .../import resolves the target
    # calendar from that object itself in that case. Required only when
    # there is nothing existing to update, i.e. importing a genuinely new
    # invitation.
    calendar_id: uuid.UUID | None = None
    link: bool = False


InvitationKind = Literal["needs_answer", "pending_review", "unfiled"]


class InvitationItemOut(BaseModel):
    """One thing that waits for the person.

    `needs_answer`: an event whose own answer is needs-action, once per
    event (a series once, at its next unanswered occurrence).
    `pending_review`: a change (REQUEST) or cancellation (CANCEL) that came
    by mail for an event already held and is not applied; confirmed with
    POST /calendar/invitations/{message_id}/import. Until then it stands
    for the answer owed on the occurrence it changes, which is not listed
    as `needs_answer` and cannot be answered.
    `unfiled`: an invitation that reached no calendar (`unlinked`) or whose
    import the server refused (`failed`), imported by the same route."""

    # The key POST /calendar/invitations/set-aside takes: `event:<object
    # id>` for a needs_answer item, `mail:<account id>:<msg_key>` otherwise.
    item: str
    kind: InvitationKind
    # pending_review for a pending_review item, unlinked or failed for an
    # unfiled one, null for needs_answer.
    status: Literal["pending_review", "unlinked", "failed"] | None
    # The invitation mail: always set on pending_review and unfiled; on
    # needs_answer the mail the event came from, when there is one.
    message_id: uuid.UUID | None
    method: Literal["REQUEST", "CANCEL"] | None
    uid: str
    summary: str
    # needs_answer: the next occurrence still unanswered. A REQUEST: the
    # time the mail proposes. A CANCEL: the time being cancelled.
    start: datetime
    end: datetime
    all_day: bool
    # A pending_review REQUEST: the time the held event has now.
    old_start: datetime | None
    old_end: datetime | None
    organizer: EventOrganizerOut | None
    # The mail's own sender address, next to the organizer it names.
    from_addr: str | None
    object_id: uuid.UUID | None
    recurrence_id: str | None
    calendar_id: uuid.UUID | None
    rrule: str | None
    # Why a failed import failed.
    error: str | None
    # What `start`-`end` overlaps, the first three; empty for a cancellation.
    overlaps: list[EventOverlapOut]
    set_aside: bool
    # Its mail is in the junk folder or carries a spam verdict.
    from_spam: bool


class InvitationListResponse(BaseModel):
    # Each kind in turn (needs_answer, pending_review, unfiled), by start.
    items: list[InvitationItemOut]
    # The items neither set aside nor from spam.
    count: int


class InvitationCountResponse(BaseModel):
    count: int


class InvitationSetAsideRequest(BaseModel):
    # Item keys as the list names them.
    items: list[str] = Field(min_length=1, max_length=500)
    # True sets them aside ("Not now"), false brings them back.
    set_aside: bool


class CalendarLinkRowOut(BaseModel):
    identity_id: uuid.UUID
    identity_address: str
    account_id: uuid.UUID
    calendar_ids: list[uuid.UUID]
    receives_invitations_calendar_id: uuid.UUID | None


class CalendarLinksOut(BaseModel):
    base_revision: int
    rows: list[CalendarLinkRowOut]


class CalendarLinkRowIn(BaseModel):
    identity_id: uuid.UUID
    calendar_ids: list[uuid.UUID]
    receives_invitations_calendar_id: uuid.UUID | None


class CalendarLinksUpdateRequest(BaseModel):
    base_revision: int
    rows: list[CalendarLinkRowIn]


# --- Contact schemas ---


class ContactEmailIO(BaseModel):
    email: str
    type: str | None = None


class ContactPhoneIO(BaseModel):
    number: str
    type: str | None = None


class ContactNameIO(BaseModel):
    """A contact's structured name (vCard N), each part "" when empty."""

    given: str = ""
    family: str = ""
    additional: str = ""
    prefix: str = ""
    suffix: str = ""


class ContactAddressIn(BaseModel):
    """A postal address as written. Sent with any part (even ""), it is
    written as those parts and `text` is ignored; sent with `text` alone,
    the text becomes the street, as one line."""

    label: str | None = None
    text: str = ""
    street: str | None = None
    postal_code: str | None = None
    city: str | None = None
    region: str | None = None
    country: str | None = None


class ContactAddressIO(ContactAddressIn):
    """A postal address as read: `text` is always filled (the parts joined
    for display: street, city, region, postal code, country) and every part
    is a string, "" when the card leaves it empty. Accepted wherever an
    address is written, as its text alone unless parts are set."""

    text: str


class ContactPhotoOut(BaseModel):
    """`kind="embedded"` -- `url` is this application's own
    `GET /contacts/:id/photo`, fetched only for a contact actually
    rendered on screen and cacheable by the browser after that (the
    same shape `ContactPhotoIndexEntry` already uses). `kind="url"` --
    `url` is a third party's address; a caller must run it through the
    same remote-content allowlist any other remote image does before ever
    putting it in an `<img src>`, never fetch it unconditionally."""

    kind: Literal["embedded", "url"]
    url: str
    # Changes whenever the picture does; the same value is the photo
    # endpoint's ETag.
    version: str | None = None


class ContactResponse(BaseModel):
    id: uuid.UUID
    addressbook_id: uuid.UUID
    addressbook_name: str
    read_only: bool
    # The name shown (vCard FN).
    summary: str
    # The structured name (vCard N); null when the card has none. A card
    # written as one string reads with everything in `family`.
    name: ContactNameIO | None = None
    emails: list[ContactEmailIO]
    organization: str | None
    title: str | None
    phones: list[ContactPhoneIO]
    addresses: list[ContactAddressIO]
    birthday: str | None
    urls: list[str]
    notes: str | None
    categories: list[str]
    photo: ContactPhotoOut | None


class ContactListResponse(BaseModel):
    """One page of the list, ordered by `summary` then id. On the first
    page only (no cursor): `total`, the number of contacts under the same
    filters (null under a `category:` group), and `sync_token`, what
    `GET /contacts/changes` takes to report every change from the moment
    this page was read -- in every address book of the caller's, whatever
    filters the page was read with."""

    contacts: list[ContactResponse]
    has_more: bool
    next_cursor: str | None = None
    total: int | None = None
    sync_token: str | None = None


class RecentContactOut(ContactResponse):
    # When mail last went to or came from one of the contact's addresses.
    last_exchanged_at: datetime


class RecentContactsResponse(BaseModel):
    contacts: list[RecentContactOut]


class ContactChangesResponse(BaseModel):
    """What changed since a sync token: contacts added or edited (or moved
    to another of the caller's address books) in `changed`, the ids of
    those deleted or no longer shown as contacts in `removed`, and the
    token for the next call. A change near a token's moment can come
    again in the next answer; applying it twice changes nothing."""

    changed: list[ContactResponse]
    removed: list[uuid.UUID]
    sync_token: str


class ContactPhotoIndexEntry(BaseModel):
    """One row's worth of what a sender-avatar lookup needs, already
    resolved server-side -- never `kind`/`url` for a caller to re-judge.
    `photo_url` is always safe to put directly in an `<img src>`: either
    this application's own same-origin photo endpoint (an embedded
    photo, fetched only for a contact actually rendered on screen and
    cacheable by the browser after that), or -- only once the account
    given to the index request has that sender allowlisted -- the
    photo's real third-party address, exactly as an allowlisted
    message's own remote images are handled."""

    contact_id: uuid.UUID
    photo_url: str
    # An embedded photo's version, as on ContactPhotoOut.
    version: str | None = None


class ContactPhotoIndexResponse(BaseModel):
    """Keyed by lower-cased email address. One request for the whole
    address book, meant to be cached client-side with a long staleTime
    and read synchronously as list rows render -- never one request per
    row or per sender scrolled into view.

    `partial` says the scan ran out of budget before reaching the end of
    the address book, so `by_email` holds what it did reach and an
    address absent from it may still have a photo. An index that covers
    the whole book and one that covers none of it are otherwise the same
    response, and a caller has no way to tell them apart."""

    by_email: dict[str, ContactPhotoIndexEntry]
    partial: bool = False


class ContactGroupOut(BaseModel):
    """One entry in the groups filter -- either a `CATEGORIES` value
    shared by however many cards, or a `KIND:group` card's own members.
    `id` is what `list_contacts`'s own `group` query param takes back:
    `category:<name>` or `group_card:<card id>`. `count` is contacts for
    a category, members for a group card -- a group card's member list
    can name a uid this mirror never resolves to a contact (an external
    address, or one PostIMAP has not synced), so it is not a promise that
    exactly `count` contacts come back when this group is selected."""

    id: str
    name: str
    kind: Literal["category", "group_card"]
    count: int


class ContactGroupsResponse(BaseModel):
    groups: list[ContactGroupOut]
    # The scan stopped before reaching the end of the address book, so a
    # category or group card absent here may still exist -- the same
    # meaning ContactPhotoIndexResponse.partial already carries.
    partial: bool = False


class ContactSearchHitOut(BaseModel):
    # None for a "recent" hit: an address mail was exchanged with, which
    # no contact carries.
    contact_id: uuid.UUID | None
    name: str
    email: str
    source: Literal["contact", "recent", "typed"]
    # When mail last went to or came from a "recent" hit's address.
    last_exchanged_at: datetime | None = None


# A generous cap on the data: URI's own string length, not a target size --
# an uploader is expected to downscale before ever reaching this, but the
# server refuses rather than accepting whatever a client sends unchecked.
# ~1MB of raw photo bytes once the base64 overhead (4/3) is backed out,
# which the vCard this becomes, and the CardDAV server storing it, can
# both be expected to hold.
_MAX_PHOTO_DATA_URL_LENGTH = 1_400_000


class ContactCreateRequest(BaseModel):
    """`summary` may be left out when `name`, `organization`, an email or
    a phone is given: the name shown is then the name's parts joined
    (prefix, given, additional, family, suffix), else the company, else the
    first address, else the first phone number."""

    addressbook_id: uuid.UUID
    summary: str | None = None
    name: ContactNameIO | None = None
    emails: list[ContactEmailIO] = Field(default_factory=list)
    organization: str | None = None
    title: str | None = None
    phones: list[ContactPhoneIO] = Field(default_factory=list)
    addresses: Sequence[ContactAddressIn] = Field(default_factory=list)
    birthday: str | None = None
    urls: list[str] = Field(default_factory=list)
    notes: str | None = None
    categories: list[str] = Field(default_factory=list)
    # A data: URI, as a browser's FileReader hands back an uploaded image.
    photo_data_url: str | None = Field(default=None, max_length=_MAX_PHOTO_DATA_URL_LENGTH)


class ContactUpdateRequest(BaseModel):
    """`name` without `summary` also sets the name shown, from the parts."""

    summary: str | None = None
    name: ContactNameIO | None = None
    emails: list[ContactEmailIO] | None = None
    organization: str | None = None
    title: str | None = None
    phones: list[ContactPhoneIO] | None = None
    addresses: Sequence[ContactAddressIn] | None = None
    birthday: str | None = None
    urls: list[str] | None = None
    notes: str | None = None
    categories: list[str] | None = None
    # "" clears an existing photo; None (unset) leaves it untouched.
    photo_data_url: str | None = Field(default=None, max_length=_MAX_PHOTO_DATA_URL_LENGTH)


# --- Orders schemas ---


class OrderListItem(BaseModel):
    """One row of the orders list -- everything a screen renders without
    opening the order."""

    id: uuid.UUID
    merchant: str
    subject: str
    status: str
    title: str
    is_open: bool
    is_favorite: bool
    is_sealed: bool
    open_set_by: Literal["ai", "user", "auto"]
    expected_until: date | None
    icon: str
    summary_preview: str
    kind: Literal["ticket", "order", "other"]
    kind_set_by: Literal["ai", "user"]
    event_start: date | None
    event_end: date | None
    # Where the entry sits on the tickets timeline: event_start, else the
    # UTC date of its first activity. Computed by the server, never by a
    # client.
    timeline_date: date | None
    first_mail_at: datetime | None
    last_mail_at: datetime | None
    first_activity_at: datetime | None
    last_activity_at: datetime | None
    mail_count: int
    file_count: int
    account_ids: list[uuid.UUID]
    text_stale: bool
    updated_at: datetime


class OrderListResponse(BaseModel):
    items: list[OrderListItem]
    has_more: bool
    next_cursor: str | None = None


class OrderCodeOut(BaseModel):
    """A barcode a document carries, as the fact it belongs to shows it."""

    format: str
    # The decoded text when it is printable, else null (binary payloads).
    payload_text: str | None
    image_url: str
    page: int | None


class OrderFactOut(BaseModel):
    id: uuid.UUID
    kind: Literal[
        "order_number", "booking_code", "ticket_number", "invoice_number", "tracking_number",
        "date", "time", "amount", "place", "seat", "person", "code", "link", "other",
    ]
    label: str
    value: str
    carrier: str | None
    # Built by code from carrier and value; null without a public tracking page.
    tracking_url: str | None
    code: OrderCodeOut | None
    document_id: uuid.UUID | None


class OrderMailOut(BaseModel):
    key: uuid.UUID
    account_id: uuid.UUID
    message_id: uuid.UUID | None
    thread_id: uuid.UUID | None
    location: Literal["mailbox", "glacier", "gone"]
    folder_id: uuid.UUID | None
    is_seen: bool | None
    subject: str
    from_addr: str
    received_at: datetime
    attached_by: str


class OrderDocumentOut(BaseModel):
    id: uuid.UUID
    source: Literal["mail", "file"]
    message_id: uuid.UUID | None
    attachment_id: uuid.UUID | None
    file_id: uuid.UUID | None
    filename: str
    content_type: str
    size_bytes: int | None
    received_at: datetime
    page_count: int | None
    method: str
    barcode_count: int
    # Where the bytes are; null when a mail document's attachment cannot be
    # found any more.
    download_url: str | None


class OrderDetail(OrderListItem):
    summary: str
    facts: list[OrderFactOut]
    mails: list[OrderMailOut]
    documents: list[OrderDocumentOut]


class OrderFileStatus(BaseModel):
    """Where a file added to the register stands: `pending` until the file
    job has placed it, `attached` once it belongs to an entry (`order_id`),
    `failed` with `last_error` when placing it failed."""

    file_id: uuid.UUID
    order_id: uuid.UUID | None
    status: Literal["pending", "attached", "failed"]
    last_error: str | None = None


class OrderUpdateRequest(BaseModel):
    """A person's change to an order's flags and kind; an omitted field is left
    alone. Setting is_open or kind records that a person decided it."""

    is_favorite: bool | None = None
    is_open: bool | None = None
    is_sealed: bool | None = None
    kind: Literal["ticket", "order", "other"] | None = None

    @model_validator(mode="after")
    def _no_explicit_nulls(self) -> OrderUpdateRequest:
        explicit_nulls = [
            name for name in self.model_fields_set if getattr(self, name) is None
        ]
        if explicit_nulls:
            raise ValueError(f"{', '.join(sorted(explicit_nulls))} cannot be null")
        return self


class OrderMergeRequest(BaseModel):
    into: uuid.UUID


class OrderDetachRequest(BaseModel):
    move_to: uuid.UUID | None = None


class OrderDetachResponse(BaseModel):
    """The order a mail was removed from, as it stands afterwards."""

    order: OrderDetail | None = Field(
        description="Null when removing the mail emptied the order and deleted it.",
    )


class OrderCatchUpRequest(BaseModel):
    account_id: uuid.UUID
    days: int = Field(ge=1, le=365)
    dry_run: bool = False


class OrderCatchUpResponse(BaseModel):
    considered: int
    passed: int
    queued: int

"""
The assistant's wire shapes: chats, the items of a chat's transcript, the
chips items point at things with, and the payloads of the assistant's live
events.

A chat's transcript is a list of items, each of one kind out of a closed
set (ITEM_KINDS). Everything a client draws comes from the item: the server
writes every sentence, label and button from the call it made or is about to
make, so two clients show the same card and no client needs to know a tool.

Three rules keep an older client working when this grows:

- An item whose `kind` a client does not know is drawn as its
  `fallback_text` -- every item has one, in plain words.
- A chip whose `kind` a client does not know is drawn as its `label` and
  opens nothing.
- New fields are only ever added; an enum value a client does not know (a
  state, a status, an icon) is drawn as the neutral case.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal, get_args

from pydantic import BaseModel, BeforeValidator, Field, SecretStr

from mail_verdict.api.schemas import DiffRow

# --- Chips -------------------------------------------------------------------

ChipKind = Literal[
    "mail", "thread", "event", "contact", "order", "rule", "folder", "account",
    "calendar", "addressbook", "secret", "link",
]


class Chip(BaseModel):
    """A pointer at one real thing, labelled by the server from that thing.

    What `id` names, and where a client reads more for a preview or a sheet:

    - `mail`: a message id (`GET /api/messages/{id}`); `account_id` and
      `folder_id` are set, `date` is when it was received.
    - `thread`: a conversation, as the id of one message in it (the thread
      is that message's, within `account_id`).
    - `event`: a calendar object id (`GET /api/calendar/events/{id}`);
      `collection_id` is its calendar, `recurrence_id` names one occurrence
      of a series, and `starts_at`, `ends_at`, `all_day` and `color` are
      enough to draw it without the read.
    - `contact`: a contact id (`GET /api/contacts/{id}`); `collection_id` is
      its address book, `address` its first email address.
    - `order`: an order or ticket id (`GET /api/orders/{id}`).
    - `rule`: a rule's `stage_id` in the caller's pipeline document;
      `detail` is the rule as a sentence.
    - `folder`: a folder id, within `account_id`.
    - `account`: a mail account id, or a CalDAV/CardDAV account id when
      `dav` is true; `address` is its mail address where it has one.
    - `calendar`, `addressbook`: a collection id.
    - `secret`: the name of a secret of this chat; never a value.
    - `link`: a web address in `url`, shown before it is opened.

    `missing` is true when the thing no longer exists: the chip is drawn
    greyed and opens nothing.
    """

    kind: ChipKind
    id: str
    label: str
    detail: str | None = None
    missing: bool = False
    account_id: uuid.UUID | None = None
    folder_id: uuid.UUID | None = None
    collection_id: uuid.UUID | None = None
    dav: bool = False
    recurrence_id: str | None = None
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    all_day: bool | None = None
    color: str | None = None
    address: str | None = None
    date: datetime | None = None
    url: str | None = None


# --- Parts shared by several item kinds --------------------------------------

ActionStyle = Literal["primary", "secondary", "destructive"]


class ItemAction(BaseModel):
    """A button of an item that waits for the person. Pressing it is `POST
    .../items/{item_id}/answer` with `decision` set to `id`."""

    id: str
    label: str
    style: ActionStyle = "secondary"


class ItemAnswer(BaseModel):
    """Who answered a waiting item, and how. `device` is the sign-in's
    label ("iPhone"), or null when it has none."""

    decision: str
    at: datetime
    device: str | None = None


WarningLevel = Literal["caution", "danger"]
WarningCode = Literal[
    "permanent_delete", "webhook", "notify", "pipeline_effect", "too_broad", "shadowed",
    "misses_origin", "unknown_recipient", "guests_notified", "other",
]


class ItemWarning(BaseModel):
    """Something the person should see before they say yes, worked out by
    the server from what the change would do. `text` is what to show.
    `danger` is drawn so it cannot be missed.

    On a rule proposal `stage_id` names the rule it is about, and the codes
    are: `permanent_delete` (the rule deletes matching mail for good),
    `webhook` (it calls a webhook, named in `text`), `notify` (it raises a
    notification), `pipeline_effect` (it carries one of the pipeline's own
    bookkeeping effects), `too_broad` (it would have caught a large share
    of the newest mails; `text` has the numbers), `shadowed` (an earlier
    rule stops the mail before this one is reached) and `misses_origin`
    (it does not catch the mail the chat was opened on). On a send
    preview: `unknown_recipient`. On a confirmation: `guests_notified`.
    """

    code: WarningCode = "other"
    level: WarningLevel = "caution"
    text: str
    stage_id: str | None = None


class AttachmentInfo(BaseModel):
    """A file of a chat message, or of a mail about to be sent. `id` is
    set for a chat attachment (`GET .../attachments/{id}`), null for a
    mail's."""

    id: uuid.UUID | None = None
    filename: str
    content_type: str
    size_bytes: int


class _ItemBase(BaseModel):
    """What every item carries.

    `seq` is its place in the transcript and never changes. `version` is the
    chat's change counter when the item was last written: an item that
    changes (an activity line gaining a step, a confirmation being
    answered) keeps its `id` and `seq` and gets a higher `version`.
    `run_id` names the piece of work it belongs to, null for a message of
    the person's.
    """

    id: uuid.UUID
    chat_id: uuid.UUID
    seq: int
    version: int
    run_id: uuid.UUID | None = None
    created_at: datetime
    updated_at: datetime
    fallback_text: str


# --- Item kinds --------------------------------------------------------------


class UserMessageItem(_ItemBase):
    """What the person wrote. `chips` is what the chat was opened on (the
    mail of "Ask about this mail"), on its first message only."""

    kind: Literal["user_message"] = "user_message"
    text: str
    attachments: list[AttachmentInfo] = []
    chips: list[Chip] = []


class AssistantTextItem(_ItemBase):
    """The assistant's own words.

    `text` is Markdown limited to paragraphs, emphasis, lists, inline code
    and links; a client renders no image and no HTML from it and loads
    nothing from another server. `[[chip:N]]` in the text stands for
    `chips[N]`, drawn in place; a client that does not draw chips in text
    removes the marker and lists `chips` under the text. `sources` is what
    the answer drew on ("From 3 mails"). While `streaming` is true the
    text is still growing and each update carries all of it so far.
    """

    kind: Literal["assistant_text"] = "assistant_text"
    text: str
    chips: list[Chip] = []
    sources: list[Chip] = []
    streaming: bool = False


ActivityState = Literal["running", "done", "stopped", "failed"]


class ActivityStep(BaseModel):
    """One thing the assistant looked at, in plain words. `external` marks
    a step that sent something outside this server (a web search, whose
    query is in the sentence). `error` says, for a `failed` step, why it
    failed ("Searching by meaning isn't set up on this server")."""

    id: str
    sentence: str
    state: ActivityState
    chips: list[Chip] = []
    external: bool = False
    error: str | None = None


class ActivityItem(_ItemBase):
    """What the assistant is looking at, or looked at. While `state` is
    `running`, `summary` is the current step ("Searching your mail for
    heater"); afterwards it is the whole in one line ("Looked at 12 mails
    and your calendar") and `steps` unfolds it. Reading only: a change is
    a receipt."""

    kind: Literal["activity"] = "activity"
    state: ActivityState
    summary: str
    steps: list[ActivityStep] = []


ReceiptIcon = Literal[
    "move", "flag", "tag", "read", "draft", "send", "folder", "event", "contact", "order",
    "rule", "note", "account", "setting", "spam", "delete", "other",
]
ReceiptStatus = Literal["ok", "failed", "undone"]


class ReceiptRow(BaseModel):
    """One change that was made, or could not be. `sentence` says what
    happened ("Moved Invoice 4411 to Receipts"); for `failed` it says what
    did not, and `error` why. `can_undo` is whether `POST
    .../items/{item_id}/undo` would take this row back right now; where
    that ends at a known time (a send's undo window), `undo_until` is when,
    and Undo is no longer offered past it. `call_id` names the one call of
    the assistant's that made the change: rows sharing it came from the
    same call ("move these 25 mails") and may be shown as one line."""

    id: uuid.UUID
    icon: ReceiptIcon = "other"
    sentence: str
    chips: list[Chip] = []
    status: ReceiptStatus
    at: datetime
    error: str | None = None
    can_undo: bool = False
    undo_until: datetime | None = None
    call_id: str | None = None


class ReceiptItem(_ItemBase):
    """Changes the assistant made, one row each, written from the calls
    themselves. Never folded and never merged into a count."""

    kind: Literal["receipt"] = "receipt"
    rows: list[ReceiptRow]


class FieldChange(BaseModel):
    """One field an edit changes: "Time: Thu 14:00, becomes Fri 10:00".
    `before` is null for a field being set for the first time, `after`
    null for one being cleared."""

    label: str
    before: str | None = None
    after: str | None = None


ConfirmationOutcome = Literal["done", "declined", "skipped", "failed"]


class ConfirmationRow(BaseModel):
    """One change waiting for a yes. `sentence` is in the imperative
    ("Move 3 mails to Archive") and names the account, calendar or address
    book where that matters. `chips` are the things themselves, the first
    of `total_count`. `changes` is set for an edit. `outcome` is null until
    the item is answered; `skipped` is a thing that had changed meanwhile
    and was left alone, with the reason in `outcome_text`."""

    id: uuid.UUID
    sentence: str
    chips: list[Chip] = []
    total_count: int = 1
    changes: list[FieldChange] = []
    outcome: ConfirmationOutcome | None = None
    outcome_text: str | None = None


WaitingState = Literal["open", "approved", "partly_approved", "declined", "expired"]


class ConfirmationItem(_ItemBase):
    """Changes the assistant will make only after a yes.

    With `selectable` true every row has a tick box and the answer may
    name the rows to carry out (`row_ids`); the actions are then `approve`
    ("Do all 4"), `approve_selected` ("Do the ticked ones") and `decline`.
    With `selectable` false there is one row and the actions are `approve`
    and `decline` -- anything that reaches another person or destroys
    something is always such a card of its own.

    `actions` is empty once `state` is no longer `open`. Sending a chat
    message while an item is open declines it.
    """

    kind: Literal["confirmation"] = "confirmation"
    state: WaitingState
    title: str
    rows: list[ConfirmationRow]
    selectable: bool = False
    warnings: list[ItemWarning] = []
    actions: list[ItemAction] = []
    answer: ItemAnswer | None = None
    expires_at: datetime | None = None


class SendIdentity(BaseModel):
    """An address mail can be sent from. `identity_id` is null for the
    account's own address where the account has no identity of its own;
    choosing it is sending with `from_identity_id` left out."""

    identity_id: uuid.UUID | None = None
    account_id: uuid.UUID
    address: str
    name: str | None = None


class SendRecipient(BaseModel):
    """`known` is false for an address that is in none of the person's
    address books and that they have never written to."""

    address: str
    name: str | None = None
    known: bool = True


SendPreviewState = Literal[
    "open", "sent", "kept_as_draft", "editing", "declined", "expired", "cancelled",
]


class SendPreviewItem(_ItemBase):
    """A mail the assistant wants to send, shown whole before anything
    leaves. It exists as a draft (`draft_message_id`, in `account_id`).

    Actions: `send`, `edit` (the client opens the draft in its composer;
    the item becomes `editing` and the assistant sends nothing), `keep`
    (stays a draft) and `decline` (the draft is removed). `send` may carry
    `from_identity_id`, one of `from_options`. After `send`, `outbox_id`
    names the queued mail and `undo_send_until` is how long the ordinary
    undo-send (`POST /api/outbox/pending/{outbox_id}/cancel`) still works;
    a send taken back that way turns the item `cancelled`.
    """

    kind: Literal["send_preview"] = "send_preview"
    state: SendPreviewState
    account_id: uuid.UUID
    draft_message_id: uuid.UUID | None = None
    from_identity: SendIdentity
    from_options: list[SendIdentity] = []
    to: list[SendRecipient]
    cc: list[SendRecipient] = []
    bcc: list[SendRecipient] = []
    subject: str
    body_text: str
    attachments: list[AttachmentInfo] = []
    in_reply_to: Chip | None = None
    warnings: list[ItemWarning] = []
    actions: list[ItemAction] = []
    answer: ItemAnswer | None = None
    expires_at: datetime | None = None
    outbox_id: uuid.UUID | None = None
    undo_send_until: datetime | None = None


RuleChangeKind = Literal["added", "changed", "moved", "removed"]


class RuleProposalRule(BaseModel):
    """One rule the proposal adds, changes, moves or removes.
    `sentence_before` and `sentence_after` are the rule in words, null for
    the side that does not exist; `text_before`, `text_after` and `diff`
    are the same as JSON, for a details view."""

    change: RuleChangeKind
    stage_id: str
    name: str
    sentence_before: str | None = None
    sentence_after: str | None = None
    text_before: str | None = None
    text_after: str | None = None
    diff: list[DiffRow] = []


class RuleProposalTest(BaseModel):
    """What the touched rules catch among the person's newest mails,
    before and after. `examples` are mails newly caught. `catches_origin`
    says whether the mail the chat was opened on is caught; null for a
    chat opened on none."""

    sample_size: int
    matched_before: int
    matched_after: int
    examples: list[Chip] = []
    catches_origin: bool | None = None


RuleProposalState = Literal["open", "accepted", "declined", "replaced", "stale", "expired"]


class RuleProposalItem(_ItemBase):
    """A change to the person's rules, which exists only after `accept`.
    It may carry any effect a rule written by hand may; `warnings` says
    what it would do that a person must not overlook, and a client shows
    every one of them above the buttons. `replaced` is a proposal a later
    one took the place of; `stale` one whose rules were changed elsewhere
    before it was answered. Actions: `accept` and `decline`."""

    kind: Literal["rule_proposal"] = "rule_proposal"
    state: RuleProposalState
    title: str
    rules: list[RuleProposalRule]
    accounts: list[Chip] = []
    test: RuleProposalTest | None = None
    warnings: list[ItemWarning] = []
    actions: list[ItemAction] = []
    answer: ItemAnswer | None = None
    expires_at: datetime | None = None


SecretRequestState = Literal["open", "filled", "cancelled"]


class SecretRequestItem(_ItemBase):
    """The assistant needs a value only the person has. The client shows
    `prompt`, a masked field labelled `field_label` and Save, which is `PUT
    .../secrets/{secret_name}`; the item then turns `filled` by itself and
    the assistant carries on. Action: `cancel`."""

    kind: Literal["secret_request"] = "secret_request"
    state: SecretRequestState
    prompt: str
    secret_name: str
    field_label: str
    help_url: str | None = None
    help_label: str | None = None
    actions: list[ItemAction] = []


ConnectionRowId = Literal["incoming", "outgoing", "server", "folders"]
ConnectionRowStatus = Literal["pending", "ok", "failed", "unchecked"]
ConnectionFailure = Literal[
    "auth", "app_password_required", "imap_disabled", "host_not_found", "refused", "tls",
    "timeout", "unsupported", "other",
]


class ConnectionTestRow(BaseModel):
    """One half of a sign-in test. `incoming` and `outgoing` are a mail
    account's two servers, `server` a calendar and contacts server,
    `folders` what was found after signing in. `unchecked` is a half the
    test could not try; `text` says when it will be ("Checked when you
    send your first mail"). `text` is always what to show; `reason`
    classifies a failure."""

    id: ConnectionRowId
    label: str
    host: str | None = None
    status: ConnectionRowStatus
    text: str
    reason: ConnectionFailure | None = None


ConnectionTestState = Literal["running", "passed", "failed"]


class ConnectionTestItem(_ItemBase):
    """A sign-in test of an account being set up, and its result. On
    `passed`, `account` is the account that now exists and the client
    offers to open it; `folders_synced` of `folders_total` counts its
    first sync while that runs. On `failed` no account was left behind."""

    kind: Literal["connection_test"] = "connection_test"
    state: ConnectionTestState
    title: str
    rows: list[ConnectionTestRow]
    account: Chip | None = None
    folders_synced: int | None = None
    folders_total: int | None = None


class SummaryDividerItem(_ItemBase):
    """Everything above was summarised for the assistant; the person's own
    view stays complete. `text` is the divider's line, `note` the hint
    under it, `summary` what the assistant now remembers of the earlier
    part, shown on request."""

    kind: Literal["summary_divider"] = "summary_divider"
    text: str
    note: str | None = None
    summary: str


NoticeLevel = Literal["info", "warning", "error"]
NoticeCode = Literal[
    "stopped", "step_limit", "allowance_low", "allowance_exhausted", "unavailable",
    "failed", "expired", "secret_in_message", "provider_notice", "other",
]


class NoticeItem(_ItemBase):
    """A line from the app itself: the run was stopped, the month's
    allowance is used up, the assistant cannot answer right now. `actions`
    is set where the notice asks something (`step_limit`: `continue`,
    `stop`) and emptied once answered. `secret_in_message`: a message sent
    while a key field was open looked like the value asked for, so it was
    kept as that secret and never reached the assistant; its action
    `not_password` drops the value and opens the key field again."""

    kind: Literal["notice"] = "notice"
    level: NoticeLevel = "info"
    code: NoticeCode = "other"
    text: str
    actions: list[ItemAction] = []
    answer: ItemAnswer | None = None


ChatItem = Annotated[
    UserMessageItem | AssistantTextItem | ActivityItem | ReceiptItem | ConfirmationItem
    | SendPreviewItem | RuleProposalItem | SecretRequestItem | ConnectionTestItem
    | SummaryDividerItem | NoticeItem,
    Field(discriminator="kind"),
]

ITEM_MODELS: tuple[type[_ItemBase], ...] = (
    UserMessageItem, AssistantTextItem, ActivityItem, ReceiptItem, ConfirmationItem,
    SendPreviewItem, RuleProposalItem, SecretRequestItem, ConnectionTestItem,
    SummaryDividerItem, NoticeItem,
)
# Every item kind there is.
ITEM_KINDS: tuple[str, ...] = tuple(
    get_args(model.model_fields["kind"].annotation)[0] for model in ITEM_MODELS
)


# --- Chats -------------------------------------------------------------------

StarterKind = Literal["blank", "mail", "rule", "setup_mail", "setup_dav", "fix_account"]
MailIntent = Literal["ask", "summarise", "draft_reply", "add_to_calendar", "add_to_contacts"]
ChatStatus = Literal["idle", "running", "waiting", "failed"]


class ChatStarter(BaseModel):
    """Where a chat was opened from, and on what.

    - `blank`: the Assistant screen.
    - `mail`: an open mail (`message_id`), with what the person chose to
      do about it in `intent`.
    - `rule`: "Add rule" on a mail (`message_id`), or "Describe a rule"
      with none.
    - `setup_mail`: adding a mail account for `email`, the address alone;
      the assistant asks for the password through a secret request.
    - `setup_dav`: adding calendars and contacts. `url` and `username` are
      optional: without them the person says in `text` what they want to
      add ("my Nextcloud calendar") and the assistant asks for the rest.
    - `fix_account`: an account in error, as `account_id` or
      `dav_account_id`.

    The server turns the starter into an instruction to the assistant the
    person does not see; a client sends no instruction of its own.
    """

    kind: StarterKind = "blank"
    intent: MailIntent | None = None
    message_id: uuid.UUID | None = None
    account_id: uuid.UUID | None = None
    dav_account_id: uuid.UUID | None = None
    email: str | None = Field(default=None, max_length=320)
    url: str | None = Field(default=None, max_length=2000)
    username: str | None = Field(default=None, max_length=320)


class ChatSummary(BaseModel):
    """A chat as its row in the list.

    `status`: `running` while the assistant works, `waiting` while an item
    waits for the person (`waiting_item_id`), `failed` when its last run
    ended in an error. `version` is the chat's item change counter, to
    compare with what a client holds. `title_is_auto` is false once the
    person renamed it.
    """

    id: uuid.UUID
    title: str
    title_is_auto: bool
    starter_kind: StarterKind
    status: ChatStatus
    waiting_item_id: uuid.UUID | None = None
    preview: str
    version: int
    created_at: datetime
    updated_at: datetime


SecretState = Literal["set", "used", "expired", "removed", "refused"]


class ChatSecret(BaseModel):
    """A secret of a chat: its name and what became of it, never its
    value. `used_for` is the account it went into once that worked.
    `refused` is a value a server turned down at sign-in; it is gone, and
    saving a new value under the same name replaces it."""

    name: str
    state: SecretState
    used_for: str | None = None
    created_at: datetime
    expires_at: datetime


class ChatDetail(ChatSummary):
    """A chat with what its screen needs beyond the items. `origin` is the
    chip of what it was opened on. `context_tokens` of `compact_at_tokens`
    is how full the assistant's view of the chat is, null before its first
    answer."""

    starter: ChatStarter
    origin: Chip | None = None
    secrets: list[ChatSecret] = []
    context_tokens: int | None = None
    compact_at_tokens: int


class ChatList(BaseModel):
    """A page of chats, newest activity first. `next_cursor` is null on
    the last page."""

    chats: list[ChatSummary]
    next_cursor: str | None = None


def _trimmed(value: object) -> object:
    return value.strip() if isinstance(value, str) else value


# A value typed or pasted into a key field. A paste often carries a line
# break or a space at either end, which no password is meant to have, so the
# ends are trimmed before the length is checked; what is inside is kept.
SecretValue = Annotated[
    SecretStr, BeforeValidator(_trimmed), Field(min_length=1, max_length=4096),
]


class SecretInput(BaseModel):
    """A secret typed into a key field: its name and its value."""

    name: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    value: SecretValue


class ChatCreateRequest(BaseModel):
    """Open a chat. With `text` the assistant starts answering at once;
    `secrets` are stored before it does. A setup chat (`setup_mail`,
    `setup_dav`, `fix_account`) starts at once without `text` too: the
    assistant speaks first, so one request is the whole of "Add account".
    `timezone` is the device's IANA zone, which the assistant reads dates
    in. `client_id` is any string unique to this attempt: repeating the
    request with it answers with the chat the first one made."""

    starter: ChatStarter = ChatStarter()
    text: str | None = Field(default=None, max_length=20000)
    secrets: list[SecretInput] = Field(default=[], max_length=10)
    timezone: str | None = Field(default=None, max_length=64)
    client_id: str | None = Field(default=None, max_length=64)


class ChatUpdateRequest(BaseModel):
    """Rename a chat."""

    title: str = Field(min_length=1, max_length=200)


class MessageCreateRequest(BaseModel):
    """Say something in a chat. `attachment_ids` are files uploaded to
    this chat before. An open confirmation, send preview or rule proposal
    in the chat is declined by this message."""

    text: str = Field(min_length=1, max_length=20000)
    attachment_ids: list[uuid.UUID] = Field(default=[], max_length=10)
    timezone: str | None = Field(default=None, max_length=64)
    client_id: str | None = Field(default=None, max_length=64)


class MessageAccepted(BaseModel):
    """The message as its item, and the chat now working on it."""

    chat: ChatSummary
    item: UserMessageItem


class ItemsPage(BaseModel):
    """Items of a chat in transcript order. `version` is the chat's change
    counter at the time of the read: asking again with `since_version` set
    to it returns exactly what was added or changed afterwards."""

    items: list[ChatItem]
    version: int
    has_more: bool = False


class ItemAnswerRequest(BaseModel):
    """Press a button of a waiting item. `decision` is the action's `id`;
    `row_ids` names the rows for `approve_selected`; `from_identity_id`
    picks the sender for `send`."""

    decision: str = Field(min_length=1, max_length=40)
    row_ids: list[uuid.UUID] | None = None
    from_identity_id: uuid.UUID | None = None


class ItemUndoRequest(BaseModel):
    """Take back rows of a receipt; every row that can be, when `row_ids`
    is null."""

    row_ids: list[uuid.UUID] | None = None


class SecretSetRequest(BaseModel):
    """The value for a named secret of a chat."""

    value: SecretValue


class ToolCallDetail(BaseModel):
    """One call behind an item, for the technical details view. `result`
    is shortened."""

    tool: str
    arguments: dict[str, Any]
    result: str
    is_error: bool = False
    started_at: datetime
    duration_ms: int | None = None


class ItemDetails(BaseModel):
    """What "Show technical details" adds to one item: the model that
    produced it, the tokens of that step, and the calls."""

    item_id: uuid.UUID
    model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    calls: list[ToolCallDetail] = []


# --- The assistant as a whole ------------------------------------------------

UnavailableReason = Literal[
    "no_provider_key", "provider_unsupported", "disabled_for_user", "own_key_unreadable",
]


class AssistantAllowance(BaseModel):
    """How much of this month's allowance the person has used.
    `limited` false means there is none to run out of: no limit is set, or
    the person's own key pays (AssistantState.own_key). `resets_at` is when
    the month turns. `used_eur` is what the chats counted against the
    allowance cost this month, in euros, priced from config for display
    only; null when a model they used has no price."""

    limited: bool
    used_fraction: float
    exhausted: bool
    resets_at: datetime
    used_eur: float | None


class AssistantKeyStatus(BaseModel):
    """The person's own Anthropic key, never the key itself: whether one is
    stored and its last four characters (null when it is stored but no
    longer readable, `own_key_unreadable`). `used_eur` is what chats billed
    to it cost this month, priced as AssistantAllowance.used_eur.
    `applies` false means this server's assistant runs on another provider
    than Anthropic: a stored key is kept but not used, the allowance
    applies, and no key can be added."""

    configured: bool
    hint: str | None
    used_eur: float | None
    applies: bool


class AssistantKeyUpdate(BaseModel):
    """Store the person's own Anthropic key, replacing any earlier one."""

    key: SecretValue


class AssistantSetupUnavailable(BaseModel):
    """Why accounts cannot be added through the assistant on this server
    although it answers otherwise. `text` is the notice to show, written
    for the caller: an admin is told which setting is missing."""

    reason: Literal["no_encryption_key"]
    text: str


class AssistantState(BaseModel):
    """What a client needs before it shows the assistant at all.

    `available` false means it cannot answer; `unavailable_reason` says
    why, and adding an account falls back to the form. `setup_unavailable`
    set means it answers but cannot add or fix accounts, so adding an
    account falls back to the form as well. `provider` is the
    name of the company the person's words and mail are sent to, for the
    notice shown before the first chat. `provider_notice_pending` true means
    that notice is to be shown: the person has not yet acknowledged this
    provider (the name last acknowledged is the setting
    `provider_notice_acknowledged_provider`, which a client sets to
    `provider` when the person confirms); always false while `provider` is
    null. `waiting_chats` counts chats with
    an item waiting for the person. `own_key` is the person's own key.
    """

    available: bool
    unavailable_reason: UnavailableReason | None = None
    setup_unavailable: AssistantSetupUnavailable | None = None
    provider: str | None = None
    provider_notice_pending: bool
    web_lookup: bool
    allowance: AssistantAllowance
    own_key: AssistantKeyStatus
    waiting_chats: int
    max_attachment_bytes: int
    attachment_content_types: list[str]


class AssistantNotes(BaseModel):
    """What the assistant keeps in mind about the person, as plain text, in
    two parts: `body` is what the person wrote themselves, `assistant_body`
    what the assistant wrote down on its own (one line each, every one
    with a receipt). The person may edit or clear both."""

    body: str = Field(max_length=20000)
    assistant_body: str = Field(default="", max_length=20000)
    updated_at: datetime | None = None


class AssistantNotesUpdate(BaseModel):
    """Replace the notes, each part on its own: a part left out (null) is
    kept as it is, so saving one never overwrites the other with an older
    copy."""

    body: str | None = Field(default=None, max_length=20000)
    assistant_body: str | None = Field(default=None, max_length=20000)


class AdminAssistantUser(BaseModel):
    """One user's use of the assistant, as an admin sees it: amounts,
    never content. `monthly_allowance_tokens` is null where the instance
    default applies; `effective_allowance_tokens` is what does apply, 0
    meaning no limit. `own_key` true means their chats are billed to their
    own key and no allowance applies; the use columns count only what this
    instance's key paid. `used_eur_*` prices that use in euros (display
    only), null where a model used has no price."""

    user_id: uuid.UUID
    display_name: str
    enabled: bool
    monthly_allowance_tokens: int | None = None
    effective_allowance_tokens: int
    used_tokens_this_month: int
    used_tokens_last_month: int
    used_eur_this_month: float | None
    used_eur_last_month: float | None
    own_key: bool


class AdminAssistantUserUpdate(BaseModel):
    """Switch the assistant on or off for a user, or set their monthly
    allowance: a number of tokens, 0 for no limit, or `use_default` to go
    back to the instance default."""

    enabled: bool | None = None
    monthly_allowance_tokens: int | None = Field(default=None, ge=0)
    use_default: bool = False


# --- Live events -------------------------------------------------------------
#
# Each goes to its user's own key of the event stream and to no one else.


class AssistantChatEvent(BaseModel):
    """`assistant.chat`: a chat was opened or its row changed."""

    chat: ChatSummary


class AssistantChatDeletedEvent(BaseModel):
    """`assistant.chat_deleted`: a chat is gone."""

    chat_id: uuid.UUID


class AssistantItemEvent(BaseModel):
    """`assistant.item`: an item was added or changed. The whole item
    comes with it; a client replaces what it holds for `item.id` unless it
    already holds a higher `item.version`."""

    chat_id: uuid.UUID
    item: ChatItem


class AssistantSecretsEvent(BaseModel):
    """`assistant.secrets`: the secrets of a chat changed. Names and
    states only."""

    chat_id: uuid.UUID
    secrets: list[ChatSecret]


class AssistantNotesEvent(BaseModel):
    """`assistant.notes`: the notes changed; a client reads them again."""

    updated_at: datetime


# Event name -> the model its `data` is an instance of.
EVENT_PAYLOADS: dict[str, type[BaseModel]] = {
    "assistant.chat": AssistantChatEvent,
    "assistant.chat_deleted": AssistantChatDeletedEvent,
    "assistant.item": AssistantItemEvent,
    "assistant.secrets": AssistantSecretsEvent,
    "assistant.notes": AssistantNotesEvent,
}

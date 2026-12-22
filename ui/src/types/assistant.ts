/**
 * The assistant's wire shapes, as `src/mail_verdict/api/assistant_schemas.py`
 * defines them (snapshot: docs/api-contract/). Enum-like fields are typed as
 * the values this client knows widened by `string`: the server only ever
 * adds values, and an unknown one is drawn as the neutral case.
 */

import type { DiffRow } from "@/types/api";

/** A known value of a server enum, or a later one this client does not know. */
type Open<T extends string> = T | (string & {});

export type ChipKind =
  | "mail" | "thread" | "event" | "contact" | "order" | "rule" | "folder" | "account"
  | "calendar" | "addressbook" | "secret" | "link";

export interface Chip {
  kind: Open<ChipKind>;
  id: string;
  label: string;
  detail?: string | null;
  missing?: boolean;
  account_id?: string | null;
  folder_id?: string | null;
  collection_id?: string | null;
  dav?: boolean;
  recurrence_id?: string | null;
  starts_at?: string | null;
  ends_at?: string | null;
  all_day?: boolean | null;
  color?: string | null;
  address?: string | null;
  date?: string | null;
  url?: string | null;
}

export type ActionStyle = "primary" | "secondary" | "destructive";

export interface ItemAction {
  id: string;
  label: string;
  style?: Open<ActionStyle>;
}

export interface ItemAnswer {
  decision: string;
  at: string;
  device?: string | null;
}

export type WarningLevel = "caution" | "danger";
export type WarningCode =
  | "permanent_delete" | "webhook" | "notify" | "pipeline_effect" | "too_broad" | "shadowed"
  | "misses_origin" | "unknown_recipient" | "guests_notified" | "other";

export interface ItemWarning {
  code?: Open<WarningCode>;
  level?: Open<WarningLevel>;
  text: string;
  stage_id?: string | null;
}

export interface AttachmentInfo {
  id?: string | null;
  filename: string;
  content_type: string;
  size_bytes: number;
}

interface ItemBase {
  id: string;
  chat_id: string;
  seq: number;
  version: number;
  run_id?: string | null;
  created_at: string;
  updated_at: string;
  fallback_text: string;
}

export interface UserMessageItem extends ItemBase {
  kind: "user_message";
  text: string;
  attachments?: AttachmentInfo[];
  chips?: Chip[];
}

export interface AssistantTextItem extends ItemBase {
  kind: "assistant_text";
  text: string;
  chips?: Chip[];
  sources?: Chip[];
  streaming?: boolean;
}

export type ActivityState = "running" | "done" | "stopped" | "failed";

export interface ActivityStep {
  id: string;
  sentence: string;
  state: Open<ActivityState>;
  chips?: Chip[];
  external?: boolean;
  /** Why a `failed` step failed, in plain words. */
  error?: string | null;
}

export interface ActivityItem extends ItemBase {
  kind: "activity";
  state: Open<ActivityState>;
  summary: string;
  steps?: ActivityStep[];
}

export type ReceiptIcon =
  | "move" | "flag" | "tag" | "read" | "draft" | "send" | "folder" | "event" | "contact" | "order"
  | "rule" | "note" | "account" | "setting" | "spam" | "delete" | "other";
export type ReceiptStatus = "ok" | "failed" | "undone";

export interface ReceiptRow {
  id: string;
  icon?: Open<ReceiptIcon>;
  sentence: string;
  chips?: Chip[];
  status: Open<ReceiptStatus>;
  at: string;
  error?: string | null;
  can_undo?: boolean;
  undo_until?: string | null;
  /** The one tool call that made the row: rows sharing it came from the
   * same call and fold into one line. */
  call_id?: string | null;
}

export interface ReceiptItem extends ItemBase {
  kind: "receipt";
  rows: ReceiptRow[];
}

export interface FieldChange {
  label: string;
  before?: string | null;
  after?: string | null;
}

export type ConfirmationOutcome = "done" | "declined" | "skipped" | "failed";

export interface ConfirmationRow {
  id: string;
  sentence: string;
  chips?: Chip[];
  total_count?: number;
  changes?: FieldChange[];
  outcome?: Open<ConfirmationOutcome> | null;
  outcome_text?: string | null;
}

export type WaitingState = "open" | "approved" | "partly_approved" | "declined" | "expired";

export interface ConfirmationItem extends ItemBase {
  kind: "confirmation";
  state: Open<WaitingState>;
  title: string;
  rows: ConfirmationRow[];
  selectable?: boolean;
  warnings?: ItemWarning[];
  actions?: ItemAction[];
  answer?: ItemAnswer | null;
  expires_at?: string | null;
}

export interface SendIdentity {
  /** Null is the account's own address where it has no identity row;
   * choosing it sends without `from_identity_id`. */
  identity_id: string | null;
  account_id: string;
  address: string;
  name?: string | null;
}

export interface SendRecipient {
  address: string;
  name?: string | null;
  known?: boolean;
}

export type SendPreviewState = "open" | "sent" | "kept_as_draft" | "editing" | "declined" | "expired" | "cancelled";

export interface SendPreviewItem extends ItemBase {
  kind: "send_preview";
  state: Open<SendPreviewState>;
  account_id: string;
  draft_message_id?: string | null;
  from_identity: SendIdentity;
  from_options?: SendIdentity[];
  to: SendRecipient[];
  cc?: SendRecipient[];
  bcc?: SendRecipient[];
  subject: string;
  body_text: string;
  attachments?: AttachmentInfo[];
  in_reply_to?: Chip | null;
  warnings?: ItemWarning[];
  actions?: ItemAction[];
  answer?: ItemAnswer | null;
  expires_at?: string | null;
  outbox_id?: string | null;
  undo_send_until?: string | null;
}

export type RuleChangeKind = "added" | "changed" | "moved" | "removed";

export interface RuleProposalRule {
  change: Open<RuleChangeKind>;
  stage_id: string;
  name: string;
  sentence_before?: string | null;
  sentence_after?: string | null;
  text_before?: string | null;
  text_after?: string | null;
  diff?: DiffRow[];
}

export interface RuleProposalTest {
  sample_size: number;
  matched_before: number;
  matched_after: number;
  examples?: Chip[];
  catches_origin?: boolean | null;
}

export type RuleProposalState = "open" | "accepted" | "declined" | "replaced" | "stale" | "expired";

export interface RuleProposalItem extends ItemBase {
  kind: "rule_proposal";
  state: Open<RuleProposalState>;
  title: string;
  rules: RuleProposalRule[];
  accounts?: Chip[];
  test?: RuleProposalTest | null;
  warnings?: ItemWarning[];
  actions?: ItemAction[];
  answer?: ItemAnswer | null;
  expires_at?: string | null;
}

export type SecretRequestState = "open" | "filled" | "cancelled";

export interface SecretRequestItem extends ItemBase {
  kind: "secret_request";
  state: Open<SecretRequestState>;
  prompt: string;
  secret_name: string;
  field_label: string;
  help_url?: string | null;
  help_label?: string | null;
  actions?: ItemAction[];
}

export type ConnectionRowStatus = "pending" | "ok" | "failed" | "unchecked";

export interface ConnectionTestRow {
  id: string;
  label: string;
  host?: string | null;
  status: Open<ConnectionRowStatus>;
  text: string;
  reason?: string | null;
}

export type ConnectionTestState = "running" | "passed" | "failed";

export interface ConnectionTestItem extends ItemBase {
  kind: "connection_test";
  state: Open<ConnectionTestState>;
  title: string;
  rows: ConnectionTestRow[];
  account?: Chip | null;
  folders_synced?: number | null;
  folders_total?: number | null;
}

export interface SummaryDividerItem extends ItemBase {
  kind: "summary_divider";
  text: string;
  note?: string | null;
  summary: string;
}

export type NoticeLevel = "info" | "warning" | "error";

export interface NoticeItem extends ItemBase {
  kind: "notice";
  level?: Open<NoticeLevel>;
  code?: string;
  text: string;
  actions?: ItemAction[];
  answer?: ItemAnswer | null;
}

export type KnownChatItem =
  | UserMessageItem | AssistantTextItem | ActivityItem | ReceiptItem | ConfirmationItem
  | SendPreviewItem | RuleProposalItem | SecretRequestItem | ConnectionTestItem
  | SummaryDividerItem | NoticeItem;

/** An item of a kind added to the server after this client was built. */
export interface UnknownChatItem extends ItemBase {
  kind: string;
}

/** What the transcript holds: a known kind, or one this client draws as its
 * `fallback_text`. Narrow with `isKnownItem` before reading kind fields. */
export type ChatItem = KnownChatItem | UnknownChatItem;

export type StarterKind = "blank" | "mail" | "rule" | "setup_mail" | "setup_dav" | "fix_account";
export type MailIntent = "ask" | "summarise" | "draft_reply" | "add_to_calendar" | "add_to_contacts";
export type ChatStatus = "idle" | "running" | "waiting" | "failed";

export interface ChatStarter {
  kind?: StarterKind;
  intent?: MailIntent | null;
  message_id?: string | null;
  account_id?: string | null;
  dav_account_id?: string | null;
  email?: string | null;
  url?: string | null;
  username?: string | null;
}

export interface ChatSummary {
  id: string;
  title: string;
  title_is_auto: boolean;
  starter_kind: Open<StarterKind>;
  status: Open<ChatStatus>;
  waiting_item_id?: string | null;
  preview: string;
  version: number;
  created_at: string;
  updated_at: string;
}

export type SecretState = "set" | "used" | "refused" | "expired" | "removed";

export interface ChatSecret {
  name: string;
  state: Open<SecretState>;
  used_for?: string | null;
  created_at: string;
  expires_at: string;
}

export interface ChatDetail extends ChatSummary {
  starter: ChatStarter;
  origin?: Chip | null;
  secrets?: ChatSecret[];
  context_tokens?: number | null;
  compact_at_tokens: number;
}

export interface ChatList {
  chats: ChatSummary[];
  next_cursor?: string | null;
}

/** A value typed into a key field. Built at the moment of the request from
 * the field itself and never stored anywhere. */
export interface SecretInput {
  name: string;
  value: string;
}

export interface ChatCreateRequest {
  starter?: ChatStarter;
  text?: string | null;
  secrets?: SecretInput[];
  timezone?: string | null;
  client_id?: string | null;
}

export interface MessageCreateRequest {
  text: string;
  attachment_ids?: string[];
  timezone?: string | null;
  client_id?: string | null;
}

export interface MessageAccepted {
  chat: ChatSummary;
  item: UserMessageItem;
}

export interface ItemsPage {
  items: ChatItem[];
  version: number;
  has_more?: boolean;
}

export interface ItemAnswerRequest {
  decision: string;
  row_ids?: string[] | null;
  from_identity_id?: string | null;
}

export interface ToolCallDetail {
  tool: string;
  arguments: Record<string, unknown>;
  result: string;
  is_error?: boolean;
  started_at: string;
  duration_ms?: number | null;
}

export interface ItemDetails {
  item_id: string;
  model?: string | null;
  input_tokens?: number | null;
  output_tokens?: number | null;
  calls?: ToolCallDetail[];
}

export type UnavailableReason = "no_provider_key" | "provider_unsupported" | "disabled_for_user" | "own_key_unreadable";

export interface AssistantAllowance {
  limited: boolean;
  used_fraction: number;
  exhausted: boolean;
  resets_at: string;
  /** This month's counted use in euros; null when a model used has no price. */
  used_eur: number | null;
}

/** The person's own Anthropic key, never the key: whether one is stored,
 * its last four characters (null when it no longer decrypts) and what
 * chats billed to it cost this month. */
export interface AssistantKeyStatus {
  configured: boolean;
  hint: string | null;
  used_eur: number | null;
  /** False while this server's assistant runs on another provider than
   * Anthropic: a stored key is kept but not used, and none can be added. */
  applies: boolean;
}

export type SetupUnavailableReason = "no_encryption_key";

export interface AssistantSetupUnavailable {
  reason: Open<SetupUnavailableReason>;
  text: string;
}

export interface AssistantState {
  available: boolean;
  unavailable_reason?: Open<UnavailableReason> | null;
  setup_unavailable?: AssistantSetupUnavailable | null;
  provider?: string | null;
  /** True until the person has acknowledged `provider`; shows the notice. */
  provider_notice_pending: boolean;
  web_lookup: boolean;
  allowance: AssistantAllowance;
  own_key: AssistantKeyStatus;
  waiting_chats: number;
  max_attachment_bytes: number;
  attachment_content_types: string[];
}

export interface AssistantNotes {
  /** What the person wrote themselves. */
  body: string;
  /** What the assistant wrote down on its own, one line each. */
  assistant_body: string;
  updated_at?: string | null;
}

/** The notes' parts to save; a part left out is kept as it is. */
export interface AssistantNotesUpdate {
  body?: string;
  assistant_body?: string;
}

export interface AdminAssistantUser {
  user_id: string;
  display_name: string;
  enabled: boolean;
  monthly_allowance_tokens?: number | null;
  effective_allowance_tokens: number;
  used_tokens_this_month: number;
  used_tokens_last_month: number;
  used_eur_this_month: number | null;
  used_eur_last_month: number | null;
  /** Their own key pays; no allowance applies to them. */
  own_key: boolean;
}

export interface AdminAssistantUserUpdate {
  enabled?: boolean;
  monthly_allowance_tokens?: number | null;
  use_default?: boolean;
}

/** The `data` of the five assistant events on /api/events. */
export interface AssistantChatEvent {
  chat: ChatSummary;
}
export interface AssistantChatDeletedEvent {
  chat_id: string;
}
export interface AssistantItemEvent {
  chat_id: string;
  item: ChatItem;
}
export interface AssistantSecretsEvent {
  chat_id: string;
  secrets: ChatSecret[];
}
export interface AssistantNotesEvent {
  updated_at: string;
}

/** API response and request types matching backend Pydantic schemas. */
import type { BodyAppearance } from "@/lib/mail-appearance";

export interface TagResponse {
  tag_name: string;
  source: string;
}

export interface AttachmentSummary {
  id: string;
  filename: string | null;
  content_type: string | null;
  size_bytes: number | null;
  /** The id a `cid:` reference in the body names (without angle brackets),
   * for an inline image. */
  content_id?: string | null;
}

export interface MessageSummary {
  id: string;
  account_id: string;
  folder_id: string;
  thread_id: string;
  subject: string | null;
  from_addr: string | null;
  to_addrs: string[] | null;
  /** The name of each entry of to_addrs, null where none is known. */
  to_names?: (string | null)[];
  received_at: string | null;
  is_seen: boolean;
  is_flagged: boolean;
  is_answered: boolean;
  is_draft: boolean;
  snippet: string | null;
  /** True while imap_uid is NULL — the message just moved and IMAP has not confirmed yet. */
  pending_sync: boolean;
  /** True when the server never fetched the body because it exceeded the size limit. */
  is_truncated: boolean;
  has_attachments: boolean;
  /** The latest spam verdict; null if the message was never classified. */
  verdict_is_spam: boolean | null;
  /** Only present when the list was fetched with threaded=true. */
  /** In this list's folder and filter: what acting on the row covers. */
  thread_count?: number;
  /** In every folder: what the reader shows. */
  conversation_count?: number;
  unread_in_thread?: number;
  /** In the account's glacier -- no longer on the mail server. */
  is_glacier?: boolean;
  /**
   * When this row entered the local mirror -- what a selection snapshot
   * compares against. Present on every list row; absent on a
   * MessageDetail, which is never itself a selection target.
   */
  mirrored_at?: string;
}

export interface MessageListResponse {
  messages: MessageSummary[];
  has_more: boolean;
  next_cursor: string | null;
  /** Set only on a page fetched with `around` or `after` -- an ordinary
   * page always starts at the newest edge and has nothing newer. */
  has_more_newer: boolean;
  prev_cursor: string | null;
  /** The server's clock once the page was read -- what an action over its
   * conversation rows sends as `expand_threads_through`. */
  as_of: string | null;
}

export interface MessageDetail extends MessageSummary {
  message_id: string | null;
  cc_addrs: string[] | null;
  bcc_addrs: string[] | null;
  reply_to: string | null;
  /** Bare address the message was sent from at the SMTP level (the
   * Return-Path header) -- can differ from from_addr. */
  envelope_sender: string | null;
  in_reply_to: string | null;
  references: string[] | null;
  body_text: string | null;
  body_html: string | null;
  /** The form body_html is in (see lib/mail-appearance.ts); absent on a
   * cached copy from before the field existed, which is the plain form. */
  body_appearance?: BodyAppearance;
  size_bytes: number | null;
  keywords: string[];
  has_blocked_images: boolean;
  images_allowed: boolean;
  created_at: string;
  /** Provenance for a glaciered message: the folder it was copied out of. */
  origin_folder_name?: string | null;
  tags: TagResponse[];
  attachments: AttachmentSummary[];
  verdict: VerdictResponse | null;
}

export interface ThreadResponse {
  messages: MessageDetail[];
}

export type MessageActionType =
  | "mark_read"
  | "mark_unread"
  | "flag"
  | "unflag"
  | "move"
  | "archive"
  | "trash"
  | "expunge"
  | "spam"
  | "not_spam"
  | "keyword_add"
  | "keyword_remove";

/**
 * The actions a single message's own controls offer -- a row's, the
 * reading pane's, a keyboard shortcut's. Narrower than MessageActionType,
 * which also covers the bulk and folder-level operations no per-message
 * control exposes.
 */
export type MailRowAction = Extract<
  MessageActionType,
  | "flag"
  | "unflag"
  | "archive"
  | "spam"
  | "not_spam"
  | "trash"
  | "mark_read"
  | "mark_unread"
>;

export interface MessageActionRequest {
  action: MessageActionType;
  target_folder_id?: string;
  keyword?: string;
  /** Repeats of a request carrying the same key are answered once. */
  idempotency_key?: string;
  /** Applied only if the message is still in this folder. */
  expected_folder_id?: string;
  /** Required for expunge on a message already in the glacier -- it is
   * the only copy that exists. Ignored everywhere else. */
  confirm?: boolean;
}

export interface MessageActionResponse {
  success: boolean;
  action: string;
  message_id: string;
  message: string | null;
  /** False when expected_folder_id no longer matched and nothing was written. */
  applied?: boolean;
  /** Where the message is once the action is applied. */
  folder_id?: string | null;
}

/** Which parts of a message the fulltext search endpoint scans. */
export type SearchField = "subject" | "from" | "to" | "body";

/** One search hit: MessageSummary's full shape (so a result carries the
 * same row actions a mail-list row does) plus how the query matched it.
 * Shared by both search endpoints -- match_tier ranks a fulltext hit for
 * POST /api/search (lower is a better match), and is always its default
 * for POST /api/embeddings/search, which reports a tier instead. */
export interface SearchResult extends MessageSummary {
  match_tier: number;
}

/** A semantic hit: 1 is a likely match, 2 a less likely one. */
export interface SemanticSearchHit extends SearchResult {
  tier: 1 | 2;
}

export interface SearchResponse {
  results: SearchResult[];
  has_more: boolean;
  next_cursor: string | null;
  query: string;
  total: number;
  /** Mail can be missing from the results: said beside them, and never
   * "nothing found" while it is true. */
  catching_up: boolean;
}

/** GET /api/embeddings/status -- coverage of one embedding model. */
export interface EmbeddingStatusResponse {
  model: string;
  in_scope: number;
  encoded: number;
  pending: number;
  failed: number;
  skipped: number;
  reachable: number;
  unreachable: number;
  shadowed: number;
  coverage: number;
  active: boolean;
  outstanding: number;
  cutover_ready: boolean | null;
  cutover_blocked_reason: string | null;
}

export interface SemanticSearchResponse {
  results: SemanticSearchHit[];
  query: string;
  model: string;
  catching_up: boolean;
}

export interface AccountResponse {
  id: string;
  name: string;
  imap_host: string;
  imap_port: number;
  imap_user: string;
  smtp_host: string | null;
  smtp_port: number | null;
  smtp_user: string | null;
  is_active: boolean;
  state: string;
  state_error: string | null;
  capabilities: Record<string, unknown> | null;
  emoji: string | null;
  spam_enabled: boolean;
  orders_enabled: boolean;
  folder_order: string[] | null;
  /** NULL is off -- no periodic Trash sweep runs for this account. */
  trash_retention_days: number | null;
  /** NULL is off -- no periodic Junk sweep runs for this account. Independently
   * configurable from trash_retention_days, not the same period applied twice. */
  junk_retention_days: number | null;
  glacier_enabled: boolean;
  /** The glacier's synthetic folder id once assigned -- kept across a disable. */
  glacier_folder_id: string | null;
  /** NULL is off -- no automatic sweep moves archived mail into the glacier. */
  glacier_auto_days: number | null;
  /** Why the automatic sweep's last tick considering this account skipped
   * it, or null once a tick actually proceeds. Some reasons (auto-sweep
   * not configured) are expected; others (an unacknowledged sync
   * failure) never self-clear on their own. */
  glacier_sweep_last_refusal: string | null;
  created_at: string;
  updated_at: string;
}

export interface AccountCreateRequest {
  name: string;
  imap_host: string;
  imap_port: number;
  imap_user: string;
  imap_password?: string;
  smtp_host?: string;
  smtp_port?: number;
  smtp_user?: string;
  smtp_password?: string;
  spam_enabled?: boolean;
  orders_enabled?: boolean;
  trash_retention_days?: number | null;
  junk_retention_days?: number | null;
}

/**
 * imap_host/imap_port are insert-only under PostIMAP's contract -- changing
 * the IMAP host requires deleting and re-adding the account. imap_user is
 * updatable; a PostIMAP too old to grant it answers 501.
 */
export interface AccountUpdateRequest {
  name?: string;
  imap_user?: string;
  imap_password?: string;
  smtp_host?: string;
  smtp_port?: number;
  smtp_user?: string;
  smtp_password?: string;
  is_active?: boolean;
  spam_enabled?: boolean;
  orders_enabled?: boolean;
  trash_retention_days?: number | null;
  junk_retention_days?: number | null;
  glacier_enabled?: boolean;
  glacier_auto_days?: number | null;
}

export interface FolderResponse {
  id: string;
  account_id: string;
  imap_name: string;
  display_name: string | null;
  /** Effective special_use — folder_prefs.special_use_override coalesced with the server's own value. */
  special_use: string | null;
  mailbox_id: string | null;
  /** Every unified view this folder belongs to, in sidebar order. */
  unified_view_ids: string[];
  is_visible: boolean;
  /** Whether mail in this folder is classified and embedded: its role and its own switch combined. */
  pipeline_enabled: boolean;
  initial_sync_done: boolean;
  last_synced_at: string | null;
  sync_error: string | null;
  created_at: string | null;
  unread_count: number;
  total_count: number;
  /** "glacier" for the one synthetic per-account folder representing the glacier. */
  kind: 'imap' | 'glacier';
}

export interface FolderPrefsUpdate {
  is_visible?: boolean;
  display_name?: string | null;
  /** The folder's complete set of unified views; [] removes it from all. */
  unified_view_ids?: string[];
  special_use_override?: string | null;
  /** false takes the folder out of the pipeline and the semantic index; true or null returns the decision to its role. */
  pipeline_enabled?: boolean | null;
}

/**
 * IMAP has no parent concept -- parent_id, when given, names an existing
 * folder of the same account and the full path is built server-side by
 * joining onto it with the account's separator.
 */
export interface FolderCreateRequest {
  name: string;
  parent_id?: string;
}

export interface VerdictResponse {
  id: string;
  message_id: string;
  is_spam: boolean;
  model_used: string | null;
  reasoning: string | null;
  source: string;
  created_at: string;
}

export interface FeedbackResponse {
  success: boolean;
  message_id: string;
  is_spam: boolean;
  message: string | null;
}

export interface WeeklyTrendPoint {
  week_start: string;
  total: number;
  corrections: number;
  accuracy: number;
}

export interface AccountSyncStatus {
  account_id: string;
  account_name: string;
  last_synced_at: string | null;
  folder_count: number;
  message_count: number;
}

/** GET /api/me -- the signed-in user. */
export interface MeResponse {
  user_id: string;
  email: string | null;
  display_name: string;
  role: "admin" | "user";
  disabled: boolean;
  /** What this sign-in may do; `full` is everything its user may. */
  access: AccessSummary;
}

export interface StatsResponse {
  total_messages: number;
  total_accounts: number;
  spam_caught: number;
  ham_count: number;
  false_positives: number;
  false_negatives: number;
  fp_rate: number;
  fn_rate: number;
  accuracy: number;
  weekly_trend: WeeklyTrendPoint[];
  account_sync: AccountSyncStatus[];
}

/** Names of `/api/events` SSE event types the client subscribes to. */
export type SSEEventType =
  | "mail.new"
  | "mail.updated"
  | "mail.deleted"
  | "folder.synced"
  | "folder.changed"
  | "account.changed"
  | "outbox.updated"
  | "verdict.issued"
  | "notification.new"
  | "pipeline.run_finished"
  | "calendar.object"
  | "calendar.collection"
  | "calendar.links_changed"
  | "calendar.account"
  | "contact.object"
  | "contact.collection"
  | "settings.changed"
  | "identity.changed"
  | "access_key.changed"
  | "pipeline.document_changed"
  | "resync";

export interface SSEEvent {
  event_type?: string;
  /** The row's own id -- present on mail.*, verdict.issued (also as message_id) and outbox.updated. */
  id?: string;
  account_id?: string;
  folder_id?: string;
  folder_name?: string;
  message_id?: string;
  outbox_id?: string;
  is_seen?: boolean;
  is_flagged?: boolean;
  is_spam?: boolean;
  source?: string;
  /** Outbox status on outbox.updated; pipeline run status on pipeline.run_finished. */
  status?: OutboxStatus | string;
  /** On a dead outbox row: `unconfirmed` means it may have been sent. */
  error_class?: string | null;
  /** Outbox row kind, e.g. "send" or "draft". */
  kind?: string;
  /** Present on pipeline.run_finished. */
  run_id?: string;
  halted_at?: string | null;
  /** Fields that changed on a mail.updated event, e.g. ["imap_uid"] confirms a move. */
  changed?: string[];
  /** "sync" = PostIMAP-originated, "app" = echo of our own write. */
  origin?: "sync" | "app";
  /** True on folder.synced when this was the initial backfill. */
  backfill?: boolean;
  timestamp: string;
  old_folder_id?: string;
  /** Present on calendar.* and contact.* events. */
  calendar_id?: string;
  dav_account_id?: string;
  addressbook_id?: string;
  /** Present on calendar.object, for targeting which cached month chunks
   * a change can affect rather than invalidating every one. `is_recurring:
   * null` and a missing dtstart/dtend both mean "can't target this one",
   * the same as an older server that doesn't send these fields at all. */
  dtstart?: string | null;
  dtend?: string | null;
  is_recurring?: boolean | null;
  /** Present on outbox.updated when the row is an iTIP reply, not a mail send. */
  itip?: "reply";
  /** The settings category that changed, on settings.changed -- omitted
   * when one write touched several (bulk import). */
  category?: string;
  /** Present on alert.new -- the same fields AlertResponse itself carries,
   * so an open page can raise a notification and refresh its list without
   * a round trip back to GET /api/alerts. */
  title?: string | null;
  body?: string | null;
  url?: string | null;
  /** Present on order.updated. */
  order_id?: string;
  change?: "created" | "updated" | "deleted";
}

/** One alerts row -- see AlertResponse in the backend schema. */
export interface AlertResponse {
  id: string;
  kind: string;
  title: string | null;
  body: string | null;
  url: string | null;
  account_id: string | null;
  message_id: string | null;
  folder_id: string | null;
  delivered_at: string | null;
  dismissed_at: string | null;
  created_at: string;
}

export interface AlertUnseenCountResponse {
  unseen: number;
  /** The same count per alert kind -- lib/bell-badge.ts decides which
   * kinds the badge counts. */
  by_kind: Record<string, number>;
}

/** See VapidPublicKeyResponse in the backend schema. */
export interface VapidPublicKeyResponse {
  available: boolean;
  public_key: string | null;
}

/** One registered device -- see PushSubscriptionResponse in the backend
 * schema. Never carries endpoint/keys, the same write-only discipline a
 * provider API key follows. */
export interface PushSubscriptionResponse {
  id: string;
  /** "webpush" is a browser, "native" a phone app. */
  transport: "webpush" | "native";
  label: string | null;
  alert_folder_ids: string[] | null;
  reminders_enabled: boolean;
  invitations_enabled: boolean;
  /** Channels this device is not pushed on -- see PUSH_CHANNELS. */
  muted_channels: string[];
  /** The IANA zone the device last reported. */
  time_zone: string | null;
  created_at: string;
  last_seen_at: string | null;
  failed_at: string | null;
}

/** The notification badge -- the server decides what it counts
 * (alerts/badge.py). */
export interface AlertBadgeResponse {
  count: number;
}

export interface ImageExceptionResponse {
  id: string;
  type: "sender" | "domain";
  value: string;
  created_at: string;
}

/** A stored secret as the server shows it: the name, never the value. */
export interface SecretResponse {
  id: string;
  name: string;
  created_at: string;
  updated_at: string;
}

export interface ImageExceptionCreate {
  type: "sender" | "domain";
  value: string;
}

export interface FolderOrderItem {
  folder_id: string;
  imap_name: string;
  display_name: string | null;
  special_use: string | null;
  is_visible: boolean;
  /** Whether mail in this folder is classified and embedded: its role and its own switch combined. */
  pipeline_enabled: boolean;
  unread_count: number;
  total_count: number;
  /** "glacier" for the one synthetic per-account folder representing the glacier. */
  kind: 'imap' | 'glacier';
}

export interface FolderOrderResponse {
  folders: FolderOrderItem[];
}

export interface FolderOrderUpdate {
  order: string[];
}

// --- Bulk action types (client-held selection, server-side scope) ---

export type BulkActionType =
  | "move"
  | "mark_read"
  | "mark_unread"
  | "flag"
  | "unflag"
  | "archive"
  | "trash"
  | "expunge"
  | "spam"
  | "not_spam";

export interface BulkActionScope {
  folder_id: string;
  filter?: "unread" | "all";
  exclude_ids?: string[];
  /** Conversations left out whole: no message of these threads is acted on. */
  exclude_thread_ids?: string[];
  /** From GET .../messages/selection -- required, never defaulted. */
  snapshot_at: string;
}

/** ids and scope may be given together (a predicate plus rows ticked on top of it); at least one is required. */
export type BulkActionTarget = { ids?: string[]; scope?: BulkActionScope; expand_threads?: boolean };

export type BulkActionRequest = BulkActionTarget & {
  action: BulkActionType;
  target_folder_id?: string;
  /** Each id stands for its whole conversation within its folder -- what a
   * row in a list grouped by conversation is. Ignored for expunge. */
  expand_threads?: boolean;
  /** Repeats back a count already shown to the user before this request
   * was sent -- the server 409s naming the current count if it disagrees,
   * rather than acting on a number nobody actually confirmed. */
  confirm_message_count?: number;
  /** Required for expunge over a selection already in the glacier -- each
   * row is its only remaining copy. Ignored everywhere else, including an
   * ordinary expunge. */
  confirm?: boolean;
  /** Repeats of a request carrying the same key are answered once. */
  idempotency_key?: string;
  /** Per id, the folder it must still be in to be acted on. */
  expected_folder_ids?: Record<string, string>;
  /** With expand_threads: only members mirrored at or before this instant. */
  expand_threads_through?: string;
};

export interface BulkActionResponse {
  success: boolean;
  action: string;
  affected_count: number;
  errors: string[];
  /** With expand_threads: every message acted on and its folder before. */
  sources: Array<{ id: string; folder_id: string }>;
  /** Ids not acted on: gone, or no longer in their expected folder. */
  skipped_ids?: string[];
  /** Where a moving action filed the messages. */
  target_folder_id?: string | null;
}

/** GET .../messages/selection -- an instant and a count from one statement. */
export interface SelectionSnapshotResponse {
  snapshot_at: string;
  count: number;
}

// --- Unified view types ---

export interface UnifiedFolderSource {
  account_id: string;
  account_name: string;
  account_emoji: string | null;
  folder_id: string;
  imap_name: string;
  special_use: string | null;
}

/** A unified view with its member folders and summed counts. Its
 * `unified_name` is also how the mail URL and the list address it. */
export interface UnifiedFolderResponse {
  id: string;
  unified_name: string;
  emoji: string | null;
  folders: UnifiedFolderSource[];
  unread_count: number;
  total_count: number;
}

export interface UnifiedViewResponse {
  id: string;
  name: string;
  emoji: string | null;
  position: number;
}

/** Where a message is now -- GET /messages/{id}/location. */
export interface MessageLocation {
  id: string;
  account_id: string;
  folder_id: string;
  thread_id: string;
}

export interface UnifiedFolderOrderResponse {
  order: string[];
}

export interface AccountOrderResponse {
  order: string[];
}

export interface SyncStatusResponse {
  account_id: string;
  state: string;
  state_error: string | null;
  last_full_sync: string | null;
  last_incr_sync: string | null;
  sync_tier: string | null;
  folders_synced: number;
  folders_total: number;
  messages_synced: number;
  error_count: number;
  last_error: string | null;
  updated_at: string | null;
}

// --- Outbox (send / draft / append) ---

/** "append" is server-internal (the glacier's own restore mechanism) --
 * never a kind the web's own compose flow creates, but a real value an
 * outbox row read back from the server can carry. */
export type OutboxKind = "send" | "draft" | "append";
export type OutboxStatus = "pending" | "processing" | "sent" | "failed" | "dead";

export interface OutboxCreateRequest {
  account_id: string;
  kind: OutboxKind;
  to: string[];
  cc?: string[];
  bcc?: string[];
  subject: string;
  body_text: string;
  body_html?: string;
  in_reply_to?: string;
  references?: string[];
  /** The identity to send as. Falls back to the account's default
   * identity, or accounts.imap_user if it has none at all. */
  identity_id?: string;
  /** The messages.id of a draft this row replaces -- editing or sending a
   * draft leaves no duplicate behind. Requires PostIMAP >= 1.4.0. */
  replaces_message_id?: string;
  /** Aligned 1:1 with the uploaded attachment files: null for an
   * ordinary attachment, or the content id a matching cid:<value>
   * reference inside body_html resolves to for an inline image. */
  inline_attachment_content_ids?: (string | null)[];
  /** Generated once per composed message and kind -- a repeat of a
   * request carrying it returns the row the first one created. */
  idempotency_key?: string;
}

/** A message's body as safe-to-send HTML, for a reply or forward quote. */
export interface MessageQuoteResponse {
  html: string;
}

export interface OutboxAttachmentSummary {
  id: string;
  filename: string;
  content_type: string | null;
  size_bytes: number | null;
}

export interface OutboxResponse {
  id: string;
  account_id: string;
  kind: OutboxKind;
  status: OutboxStatus;
  to: string[];
  cc: string[] | null;
  bcc: string[] | null;
  subject: string | null;
  error: string | null;
  error_class: string | null;
  /** What to call the outcome where "failed" would be wrong ("May have been sent"). */
  headline: string | null;
  attachments: OutboxAttachmentSummary[];
  repeated: RepeatedRequest | null;
  created_at: string;
  updated_at: string;
}

/** Set in the answer to a request whose idempotency key was used before:
 * whether the message that one made is the mail of this request, or an earlier
 * version of it. */
export type RepeatedRequest = "same" | "different";

/** A send still held in its undo window -- not yet an outbox row at all.
 * Distinguished from OutboxResponse by the presence of send_after. */
/** A staged send's attachment, without its bytes. content_id is set for a
 * pasted image the body references as `cid:<content_id>`. */
export interface PendingSendAttachmentSummary {
  id: string;
  filename: string | null;
  content_type: string | null;
  size_bytes: number | null;
  content_id: string | null;
}

export interface PendingSendResponse {
  id: string;
  account_id: string;
  send_after: string;
  created_at: string;
  from_addr: string | null;
  to: string[];
  cc: string[] | null;
  bcc: string[] | null;
  subject: string | null;
  body_text: string | null;
  body_html: string | null;
  in_reply_to: string | null;
  references: string[] | null;
  replaces_message_id: string | null;
  /** Taken back: only the answer to a repeated request carries one. */
  cancelled_at: string | null;
  repeated: RepeatedRequest | null;
  attachments: PendingSendAttachmentSummary[];
}

/** A message the server gave up, as it was written. */
export interface UnsentMessageResponse {
  id: string;
  account_id: string;
  kind: string;
  may_have_been_sent: boolean;
  from_addr: string | null;
  to: string[];
  cc: string[] | null;
  bcc: string[] | null;
  subject: string | null;
  body_text: string | null;
  body_html: string | null;
  in_reply_to: string | null;
  references: string[] | null;
  replaces_message_id: string | null;
  attachments: PendingSendAttachmentSummary[];
}

export type OutboxCreateResult = OutboxResponse | PendingSendResponse;

// --- Notification centre ---

export interface NotificationResponse {
  id: number;
  account_id: string;
  action: string;
  message_id: string | null;
  folder_id: string | null;
  outbox_id: string | null;
  error: string | null;
  error_class: string | null;
  /** What to call it where "failed" would be wrong ("Sent, but not to ..."). */
  headline: string | null;
  detail: Record<string, unknown> | null;
  acknowledged_at: string | null;
  reverted_at: string | null;
  created_at: string;
}

export interface NotificationCountResponse {
  unacknowledged: number;
}

// --- Pipeline ---

export type StageRunsOn = "live" | "historical";

/** One registered stage type's JSON Schema for its `config` field. */
export interface StageTypeOut {
  type: string;
  runs_on: StageRunsOn[];
  schema: JsonSchema;
}

/** A (subset of) JSON Schema, enough to drive a generated form. */
export interface JsonSchema {
  type?: string;
  title?: string;
  description?: string;
  properties?: Record<string, JsonSchemaProperty>;
  required?: string[];
  additionalProperties?: boolean;
}

export interface JsonSchemaProperty {
  type?: string;
  title?: string;
  description?: string;
  enum?: string[];
  default?: unknown;
  anyOf?: JsonSchemaProperty[];
  items?: JsonSchemaProperty;
}

export interface StageOut {
  stage_id: string;
  type: string;
  name: string;
  config: Record<string, unknown>;
  enabled: boolean;
  halt: boolean;
  accounts: string[] | null;
}

export interface PipelineHealthEntry {
  stage_id: string;
  account_id: string;
  reference: string;
  ok: boolean;
  detail: string | null;
}

export interface PipelineDocument {
  revision: number;
  enabled: boolean;
  stages: StageOut[];
  warnings: PipelineHealthEntry[];
}

export interface PipelineWriteRequest {
  base_revision?: number | null;
  enabled?: boolean;
  stages?: Record<string, unknown>[];
}

export interface StageCreateRequest {
  stage_id: string;
  type: string;
  name?: string | null;
  config?: Record<string, unknown>;
  enabled?: boolean;
  halt?: boolean;
  accounts?: string[] | null;
  position?: number | null;
  base_revision?: number | null;
}

export interface StageUpdateRequest {
  name?: string | null;
  config?: Record<string, unknown> | null;
  enabled?: boolean | null;
  halt?: boolean | null;
  accounts?: string[] | null;
  base_revision?: number | null;
}

export interface PipelineRevisionSummary {
  revision: number;
  note: string | null;
  created_at: string;
}

export type PipelineTestOrigin = "live" | "historical";

export interface PipelineTestRequest {
  message_id: string;
  origin?: PipelineTestOrigin;
}

export interface PipelineTraceEntry {
  stage_id: string;
  type: string;
  matched?: boolean;
  halt?: boolean;
  detail?: string;
  usage?: { model?: string; latency_ms?: number } | null;
  effects?: Record<string, unknown>[];
  applied?: { effect: Record<string, unknown>; applied: boolean; detail?: string }[];
  [key: string]: unknown;
}

export interface PipelineTestResponse {
  status: string;
  skip_reason: string | null;
  trace: PipelineTraceEntry[];
}

export interface DiffSegment {
  text: string;
  /** The characters that differ from the paired removed/added line. */
  changed: boolean;
}

export interface DiffRow {
  op: "context" | "added" | "removed" | "gap";
  segments: DiffSegment[];
  /** Unchanged lines a gap row stands for. */
  skipped: number;
}

export interface PipelineRunResponse {
  id: string;
  account_id: string;
  msg_key: string;
  message_id: string | null;
  origin: string;
  apply: boolean;
  status: string;
  skip_reason: string | null;
  attempts: number;
  pipeline_rev: number | null;
  halted_at_stage: string | null;
  failed_stage: string | null;
  last_error: string | null;
  trace: PipelineTraceEntry[];
  model_calls: number;
  started_at: string | null;
  finished_at: string | null;
  created_at: string;
}

// --- Queues ---

export interface QueueConcurrency {
  target: number;
  actual: number;
  max_allowed: number;
}

export interface CircuitStatusResponse {
  state: string;
  reason: string | null;
  since: string | null;
  retry_after: string | null;
}

export interface QueueResponse {
  name: string;
  state: "running" | "paused" | string;
  concurrency: QueueConcurrency;
  depth: Record<string, number>;
  circuit: CircuitStatusResponse;
}

export interface QueuePatchRequest {
  state?: "running" | "paused";
  concurrency?: number;
  reset_circuit?: boolean;
}

// --- Calendar and contacts ---
//
// The backend that serves these is being built in parallel; the shapes below
// follow the design's specified surface so the UI can be wired up as soon as
// the endpoints answer.

/** A named sending address on a mail account -- distinct from the account
 * itself, since one mailbox can send as several addresses. */
export interface Identity {
  id: string;
  account_id: string;
  address: string;
  display_name: string | null;
  is_default: boolean;
}

export type DavAccountState = "created" | "syncing" | "active" | "error" | "disabled";

/** What a DAV account's error says went wrong; null unless `state` is error. */
export type DavStateProblem = "sign_in_refused" | "account_not_found" | "unreachable" | "unknown";

export interface DavCollectionSummary {
  id: string;
  kind: "calendar" | "addressbook";
  display_name: string | null;
  sync_tier: string | null;
  initial_sync_done: boolean;
  total_count: number;
  backfill_total: number | null;
  last_synced_at: string | null;
}

export interface DavAccountResponse {
  id: string;
  name: string;
  discovery_url: string;
  username: string;
  is_active: boolean;
  state: DavAccountState;
  state_error: string | null;
  state_problem: DavStateProblem | null;
  last_polled_at: string | null;
  collections: DavCollectionSummary[];
  created_at: string;
  updated_at: string;
}

export interface DavAccountCreateRequest {
  name: string;
  discovery_url: string;
  username: string;
  password: string;
}

export interface DavAccountUpdateRequest {
  name?: string;
  password?: string;
  is_active?: boolean;
}

/** calendar_prefs.intake is a plain database bool -- "not the intake
 * calendar" or "the intake calendar" -- so the wire type carries only
 * those two states. "Import without linking" is not a third calendar
 * state; it is per-message, ImportInvitationRequest's own `link` flag. */
export type CalendarIntake = "none" | "import_and_link";

export interface Calendar {
  id: string;
  dav_account_id: string;
  dav_account_name: string;
  display_name: string;
  /** The collection's own colour. */
  color: string;
  /** A per-user override; when set, this is what every surface renders. */
  color_override: string | null;
  /** Whether this calendar's events are drawn right now -- the sidebar's
   * own per-view checkbox. Meaningless while is_enabled is false. */
  is_visible: boolean;
  /** Whether this calendar is offered at all: the sidebar list, the
   * event editor's Calendar picker. Set only from the manage dialog. */
  is_enabled: boolean;
  read_only: boolean;
  /** The identity invitations addressed to it are attributed to and replied from. */
  identity_id: string | null;
  intake: CalendarIntake;
  supported_components: ("VEVENT" | "VTODO")[];
  /** Whether this collection can hold an event at all -- false for a
   * to-do-only one (a task list). The server decides it; nothing here
   * reads supported_components to work it out again. */
  holds_events: boolean;
  sync_error: string | null;
  initial_sync_done: boolean;
  total_count: number;
  /** The raw per-calendar override -- null means inherit the global
   * setting, the same way is_enabled's own null means nobody decided. */
  default_reminder_minutes: number | null;
  reminders_enabled: boolean | null;
  /** What a freshly created event on this calendar should actually
   * pre-fill with, already resolved -- null means no default reminder. */
  resolved_default_reminder_minutes: number | null;
  /** "Reminders from this calendar": whether its events remind the person
   * at all, on every device -- already resolved (on unless read-only when
   * nobody decided). Not the default for new events above. */
  notify_reminders: boolean;
}

export interface CalendarCreateRequest {
  dav_account_id: string;
  display_name: string;
  color?: string;
}

export interface CalendarUpdateRequest {
  display_name?: string;
  color_override?: string | null;
  is_visible?: boolean;
  is_enabled?: boolean;
  identity_id?: string | null;
  intake?: CalendarIntake;
  default_reminder_minutes?: number | null;
  reminders_enabled?: boolean | null;
  /** null puts the calendar back on its default. */
  notify_reminders?: boolean | null;
}

export type Partstat = "needs-action" | "accepted" | "declined" | "tentative";
export type AttendeeRole = "chair" | "req-participant" | "opt-participant" | "non-participant";
export type EventStatus = "confirmed" | "tentative" | "cancelled";
export type EventTransparency = "opaque" | "transparent";

/** One DISPLAY alarm -- exactly one of the two is set. offset_minutes
 * keeps iCalendar's own sign convention (negative = before the start,
 * positive = after), matching the server's own Reminder shape exactly:
 * a reminder read back is what a client would send to recreate it. */
export interface EventReminder {
  offset_minutes: number | null;
  at: string | null;
  /** Read only: the firing this occurrence gives the reminder, null where
   * it does not fire on this instance. Ignored when sent back. */
  id?: string | null;
  fires_at?: string | null;
}

/** Who a write mailed, by kind of mail -- the server's own decision, set on
 * the answer of a create, an edit or a revert, null on every read. */
export interface EventMailed {
  invited: string[];
  updated: string[];
  cancelled: string[];
}
/** "unknown" is the ITIP-reply-summary's own fallback once the outbox row
 * it points at has aged out of retention -- not a status a real outbox row
 * ever carries, so it lives here rather than on OutboxStatus itself. */
export type OutboxItipStatus = OutboxStatus | "unknown";

export interface EventAttendee {
  email: string;
  cn: string | null;
  partstat: Partstat;
  role: AttendeeRole;
}

/** The last outbox row this identity's `respond` produced for this object --
 * null until an RSVP has ever been sent, so a reply that never reaches the
 * organizer can be told apart from one that was never attempted. */
export interface OwnReply {
  partstat: Partstat;
  outbox_id: string;
  outbox_status: OutboxItipStatus;
  error: string | null;
  updated_at: string;
}

export interface EventInstance {
  object_id: string;
  /** Set on a modified occurrence of a recurring series; null on the master. */
  recurrence_id: string | null;
  calendar_id: string;
  uid: string;
  summary: string;
  dtstart: string;
  dtend: string;
  tz: string | null;
  all_day: boolean;
  location: string | null;
  description: string | null;
  status: EventStatus;
  sequence: number;
  /** null when the event does not repeat. */
  rrule: string | null;
  organizer: { email: string; cn: string | null } | null;
  attendees: EventAttendee[];
  /** This identity's own partstat on the event, when it is an attendee. */
  partstat: Partstat | null;
  is_recurring: boolean;
  is_exception: boolean;
  /** True while the write has not been confirmed by the server yet (etag IS NULL). */
  pending: boolean;
  sync_error: string | null;
  own_reply: OwnReply | null;
  source_message_id: string | null;
  read_only: boolean;
  reminders: EventReminder[];
  transparency: EventTransparency;
  /** The event's own link, only when it is an http or https address. */
  url?: string | null;
  /** Whether this occurrence reminds the person at all. */
  reminds?: boolean;
  /** A change or cancellation of this occurrence the organizer sent by
   * mail, held until the person confirms it; null when there is none. */
  held_change?: "change" | "cancellation" | null;
  mailed?: EventMailed | null;
}

export type RecurrenceScope = "this" | "following" | "all";

export interface EventCreateRequest {
  calendar_id: string;
  summary: string;
  dtstart: string;
  dtend: string;
  tz?: string;
  all_day?: boolean;
  location?: string;
  description?: string;
  rrule?: string;
  attendees?: { email: string; cn?: string }[];
  reminders?: EventReminder[];
  transparency?: EventTransparency;
  /** false stores the guests and mails them no invitation. */
  notify?: boolean;
}

export interface EventUpdateRequest {
  calendar_id?: string;
  summary?: string;
  dtstart?: string;
  dtend?: string;
  all_day?: boolean;
  location?: string;
  description?: string;
  rrule?: string;
  /** Required when the object is a recurring instance. */
  scope?: RecurrenceScope;
  recurrence_id?: string;
  /** A whole-list replace, never a per-alarm patch -- omitted means
   * unchanged, an empty list means "remove every reminder". */
  reminders?: EventReminder[];
  transparency?: EventTransparency;
  /** The whole guest list, for the whole series -- omitted means unchanged,
   * an empty list removes every guest. Only the organizer may send it. */
  attendees?: { email: string; cn?: string }[];
  /** false stores the change and mails the guests nothing. */
  notify?: boolean;
}

export interface EventDeleteRequest {
  scope?: RecurrenceScope;
  recurrence_id?: string;
  /** false deletes without mailing the guests a cancellation. */
  notify?: boolean;
}

/** The answer of DELETE /calendar/events/{id}: whom the delete mailed. A
 * server that predates it answers 204 with no body. */
export interface EventDeleteResponse {
  mailed?: EventMailed | null;
}

export interface EventRevertRequest {
  /** false reverts without mailing the guests an update. */
  notify?: boolean;
}

export interface EventListResponse {
  events: EventInstance[];
  /** True when the shared expansion budget ran out before every visible
   * calendar's objects could be walked -- the month may be missing events
   * rather than genuinely empty. */
  truncated: boolean;
}

export interface RespondRequest {
  identity_id: string;
  partstat: "accepted" | "declined" | "tentative";
  comment?: string;
  /** One occurrence of a series to answer; omitted answers the whole series. */
  recurrence_id?: string;
  /** false records the answer without mailing the organizer. */
  send_reply?: boolean;
  /** The person's own reminders for what they answer, never mailed:
   * omitted leaves them, a list replaces them, an empty list removes them. */
  reminders?: EventReminder[];
}

export type InvitationStatus =
  | "imported"
  | "updated"
  | "unlinked"
  | "cancelled"
  | "ignored_stale"
  | "failed"
  | "unauthorized"
  | "pending_review";

export interface Invitation {
  message_id: string;
  method: "REQUEST" | "REPLY" | "CANCEL" | "COUNTER";
  status: InvitationStatus;
  uid: string;
  summary: string;
  dtstart: string;
  dtend: string;
  all_day: boolean;
  location: string | null;
  organizer: { email: string; cn: string | null } | null;
  attendees: EventAttendee[];
  /** The address of the identity this invitation was addressed to, when found among the attendees. */
  own_address: string | null;
  sequence: number;
  calendar_id: string | null;
  calendar_name: string | null;
  object_id: string | null;
  error: string | null;
  own_reply: OwnReply | null;
  /** The message's own envelope sender -- compare against `organizer` on a pending_review card. */
  from_addr: string | null;
}

export interface ImportInvitationRequest {
  /** Required only when importing a genuinely new invitation -- confirming a pending_review
   * REQUEST/CANCEL resolves the target from the existing object itself and ignores this. */
  calendar_id?: string;
  /** Persist this calendar as the identity's default for future invitations from this address. */
  link?: boolean;
}

/** An event of the person's shown calendars that takes the same time. */
export interface EventOverlap {
  object_id: string;
  recurrence_id: string | null;
  summary: string;
  start: string;
  end: string;
  calendar_id: string;
}

/** One thing that waits for the person, from GET /calendar/invitations:
 * an event to answer (`needs_answer`), a change or cancellation by mail not
 * applied yet (`pending_review`), or an invitation in no calendar
 * (`unfiled`). */
export interface InvitationItem {
  /** The key "Not now" stores it under. */
  item: string;
  kind: "needs_answer" | "pending_review" | "unfiled";
  status: "pending_review" | "unlinked" | "failed" | null;
  /** Set on every mail item; on an answer owed, the mail the event came from. */
  message_id: string | null;
  method: "REQUEST" | "CANCEL" | null;
  uid: string;
  summary: string;
  /** An answer owed: its next occurrence needing one. A change: the proposed
   * time. A cancellation: the time being cancelled. */
  start: string;
  end: string;
  all_day: boolean;
  /** A change: the time held now. */
  old_start: string | null;
  old_end: string | null;
  organizer: { email: string; cn: string | null } | null;
  from_addr: string | null;
  object_id: string | null;
  recurrence_id: string | null;
  calendar_id: string | null;
  rrule: string | null;
  error: string | null;
  overlaps: EventOverlap[];
  set_aside: boolean;
  from_spam: boolean;
}

export interface InvitationListResponse {
  items: InvitationItem[];
  /** Items neither set aside nor from spam. */
  count: number;
}

export interface InvitationCountResponse {
  count: number;
}

export type EventSearchField = "title" | "place" | "notes" | "guest" | "organizer";

/** One event found by POST /calendar/events/search, at the occurrence shown:
 * a series' next one, or its last once it has ended. */
export interface EventSearchHit {
  object_id: string;
  recurrence_id: string | null;
  calendar_id: string;
  uid: string;
  summary: string;
  dtstart: string;
  dtend: string;
  tz: string | null;
  all_day: boolean;
  location: string | null;
  status: string;
  rrule: string | null;
  is_recurring: boolean;
  organizer: { email: string; cn: string | null } | null;
  partstat: Partstat | null;
  /** Not over yet. */
  upcoming: boolean;
  calendar_hidden: boolean;
  /** Where it matched: the title or place itself, the notes around the
   * match, or "Name <address>" of a guest or the organizer. */
  match: { field: EventSearchField; text: string };
}

export interface EventSearchResponse {
  /** Upcoming first, nearest first; then past, newest first. */
  hits: EventSearchHit[];
  next_cursor: string | null;
  /** The server's time ran out before every event was read. */
  truncated: boolean;
}

export interface CalendarLinkRow {
  identity_id: string;
  identity_address: string;
  account_id: string;
  calendar_ids: string[];
  receives_invitations_calendar_id: string | null;
}

export interface CalendarLinks {
  base_revision: number;
  rows: CalendarLinkRow[];
}

export interface CalendarLinksUpdate {
  base_revision: number;
  rows: { identity_id: string; calendar_ids: string[]; receives_invitations_calendar_id: string | null }[];
}

export interface ContactEmail {
  email: string;
  type: string | null;
}

/** `kind: "embedded"` -- `url` is a self-contained `data:` URI, already
 * mirrored, safe to render directly. `kind: "url"` -- `url` is a third
 * party's address; never put it in an `<img src>` without first running
 * it through the same remote-content allowlist any other remote image
 * does. */
export interface ContactPhoto {
  kind: "embedded" | "url";
  url: string;
}

/** A contact's structured name (vCard N), each part "" when empty. A card
 * written as one string reads with everything in `family`. */
export interface ContactName {
  given: string;
  family: string;
  additional: string;
  prefix: string;
  suffix: string;
}

/** A postal address as read: `text` is the parts joined for display, and
 * every part is a string, "" when the card leaves it empty. */
export interface ContactAddress {
  label: string | null;
  text: string;
  street?: string;
  postal_code?: string;
  city?: string;
  region?: string;
  country?: string;
}

/** A postal address as written: sent with any part, it is written as those
 * parts; with `text` alone, the text becomes the street. */
export interface ContactAddressInput {
  label?: string;
  text?: string;
  street?: string;
  postal_code?: string;
  city?: string;
  region?: string;
  country?: string;
}

export interface Contact {
  id: string;
  addressbook_id: string;
  addressbook_name: string;
  read_only: boolean;
  /** The name shown (vCard FN). */
  summary: string;
  /** null when the card has no structured name. */
  name?: ContactName | null;
  emails: ContactEmail[];
  organization: string | null;
  title: string | null;
  phones: { number: string; type: string | null }[];
  addresses: ContactAddress[];
  birthday: string | null;
  urls: string[];
  notes: string | null;
  categories: string[];
  photo: ContactPhoto | null;
}

export interface ContactListResponse {
  contacts: Contact[];
  has_more: boolean;
  next_cursor: string | null;
}

/** Already resolved server-side -- always safe to put straight into an
 * `<img src>`. See ContactPhotoIndexResponse. */
export interface ContactPhotoIndexEntry {
  contact_id: string;
  photo_url: string;
}

/** One request for the whole address book's sender-avatar photos, keyed
 * by lower-cased email -- meant to be cached with a long staleTime and
 * read synchronously as mail rows render, never re-requested per row. */
export interface ContactPhotoIndexResponse {
  by_email: Record<string, ContactPhotoIndexEntry>;
  /** The scan stopped before reaching the end of the address book, so an
   * address missing from `by_email` may still have a photo. */
  partial: boolean;
}

/** One entry in the groups filter -- a CATEGORIES value shared by however
 * many cards, or a `KIND:group` card's own members. `id` is what
 * `contacts.list`'s own `group` param takes back unchanged. */
export interface ContactGroup {
  id: string;
  name: string;
  kind: "category" | "group_card";
  count: number;
}

export interface ContactGroupsResponse {
  groups: ContactGroup[];
  /** The scan stopped before reaching the end of the address book, so a
   * group absent here may still exist -- the same meaning
   * ContactPhotoIndexResponse.partial already carries. */
  partial: boolean;
}

export interface ContactSearchHit {
  /** null for a "recent" hit, which no contact carries. */
  contact_id: string | null;
  name: string;
  email: string;
  source: "contact" | "recent" | "typed";
  /** When mail last went to or came from a "recent" hit's address. */
  last_exchanged_at?: string | null;
}

/** `summary` may be left out when `name`, `organization` or an email is
 * given: the name shown is then built from the parts. */
export interface ContactCreateRequest {
  addressbook_id: string;
  summary?: string;
  name?: ContactName;
  emails: ContactEmail[];
  organization?: string;
  title?: string;
  phones?: { number: string; type?: string }[];
  addresses?: ContactAddressInput[];
  birthday?: string;
  urls?: string[];
  notes?: string;
  categories?: string[];
  /** A data: URI, as FileReader hands back an uploaded image. */
  photo_data_url?: string;
}

export type ContactUpdateRequest = Partial<Omit<ContactCreateRequest, "addressbook_id">>;

export interface AddressbookSummary {
  id: string;
  dav_account_id: string;
  dav_account_name: string;
  display_name: string;
  read_only: boolean;
  total_count: number;
}

// --- Spam review ---

/** A message whose latest verdict calls it spam, with no user ruling
 * since -- cross-account and cross-folder, since the review screen is a
 * view over verdicts rather than a folder. */
export interface SpamReviewItem {
  message_id: string;
  account_id: string;
  folder_id: string;
  /** Whether folder_id's special_use is junk -- rejecting the verdict
   * moves the message back to the inbox only when this is true. */
  is_junk: boolean;
  subject: string | null;
  from_addr: string | null;
  /** Bare address the message was sent from at the SMTP level (the
   * Return-Path header) -- can differ from from_addr. */
  envelope_sender: string | null;
  received_at: string | null;
  snippet: string | null;
  verdict_id: string;
  model_used: string | null;
  reasoning: string | null;
  verdict_created_at: string;
}

export interface SpamReviewListResponse {
  items: SpamReviewItem[];
  has_more: boolean;
  next_cursor: string | null;
}

// --- Orders ---

export type OrderIcon =
  | "package"
  | "ticket"
  | "train"
  | "plane"
  | "bus"
  | "car"
  | "bed"
  | "food"
  | "download"
  | "wrench"
  | "receipt";

export type OrderKind = "ticket" | "order" | "other";

export interface OrderListItem {
  id: string;
  merchant: string;
  subject: string;
  status: string;
  /** subject + " — " + status, or just subject when status is empty. */
  title: string;
  is_open: boolean;
  is_favorite: boolean;
  /** A sealed order takes no further mail. */
  is_sealed: boolean;
  /** Who decided `is_open`: the model, a person, or the automatic sweep. */
  open_set_by: "ai" | "user" | "auto";
  /** YYYY-MM-DD, the model's estimate of when the order is over. */
  expected_until: string | null;
  icon: OrderIcon;
  summary_preview: string;
  /** What the entry is: something attended (ticket), something handed
   * over (order), or anything else (a subscription, a claim, a case). */
  kind: OrderKind;
  /** Who decided `kind`: the model or a person. */
  kind_set_by: "ai" | "user";
  /** YYYY-MM-DD, the first day of a ticket's event or stay. */
  event_start: string | null;
  event_end: string | null;
  /** YYYY-MM-DD, where the entry sits on the tickets timeline: the event
   * start, else the date its first mail or file arrived. Computed by the
   * server; a client never derives its own. */
  timeline_date: string | null;
  first_mail_at: string | null;
  last_mail_at: string | null;
  first_activity_at: string | null;
  last_activity_at: string | null;
  mail_count: number;
  file_count: number;
  account_ids: string[];
  text_stale: boolean;
  updated_at: string;
}

/** Every field optional, null never allowed -- an omitted field is left
 * untouched. */
export interface OrderUpdateRequest {
  is_favorite?: boolean;
  is_open?: boolean;
  is_sealed?: boolean;
  kind?: OrderKind;
}

export interface OrderListResponse {
  items: OrderListItem[];
  has_more: boolean;
  next_cursor: string | null;
}

export type OrderFactKind =
  | "order_number"
  | "booking_code"
  | "ticket_number"
  | "invoice_number"
  | "tracking_number"
  | "date"
  | "time"
  | "amount"
  | "place"
  | "seat"
  | "person"
  | "code"
  | "link"
  | "other";

/** A barcode a document carries, as the fact it belongs to shows it. */
export interface OrderCode {
  format: string;
  /** The decoded text when it is printable, else null (binary payloads). */
  payload_text: string | null;
  /** The code drawn as a PNG (`?scale=` 1..16 sets the module size). */
  image_url: string;
  page: number | null;
}

/** One entry of an order's Key facts. */
export interface OrderFact {
  id: string;
  kind: OrderFactKind;
  label: string;
  value: string;
  carrier: string | null;
  /** Built by the server from carrier and number; null without a public
   * tracking page. */
  tracking_url: string | null;
  code: OrderCode | null;
  document_id: string | null;
}

export interface OrderMail {
  /** order_mails.id -- the row's own key, not the mail's durable msg_key. */
  key: string;
  account_id: string;
  message_id: string | null;
  thread_id: string | null;
  location: "mailbox" | "glacier" | "gone";
  folder_id: string | null;
  is_seen: boolean | null;
  subject: string;
  from_addr: string;
  received_at: string;
  attached_by: "ai" | "thread" | "user";
}

/** A mail attachment or a file added by hand. */
export interface OrderDocument {
  id: string;
  source: "mail" | "file";
  message_id: string | null;
  attachment_id: string | null;
  file_id: string | null;
  filename: string;
  content_type: string;
  size_bytes: number | null;
  received_at: string;
  page_count: number | null;
  method: string;
  barcode_count: number;
  /** Where the bytes are; null when a mail attachment cannot be found
   * any more. */
  download_url: string | null;
}

/** What detaching a mail answers: the order as it stands, or null when
 * removing its last mail deleted it. */
export interface OrderDetachResponse {
  order: OrderDetail | null;
}

export interface OrderDetail extends OrderListItem {
  summary: string;
  facts: OrderFact[];
  mails: OrderMail[];
  documents: OrderDocument[];
}

/** Where a file added by hand stands: `pending` until placed in an entry,
 * `attached` once it belongs to `order_id`, `failed` with `last_error`. */
export interface OrderFileStatus {
  file_id: string;
  order_id: string | null;
  status: "pending" | "attached" | "failed";
  last_error: string | null;
}

export interface OrderCatchUpResponse {
  considered: number;
  passed: number;
  queued: number;
}

export interface ProviderKeyStatus {
  configured: boolean;
  hint: string | null;
}

/** One AI task's circuit breaker, named `<provider>:<task>`. */
export interface TaskBreakerStatus {
  name: string;
  state: "closed" | "open" | "suspended";
  reason: string | null;
  since: string | null;
  retry_after: string | null;
}

/** The token usage export to Elasticsearch: its key, the last delivery,
 * the last request's error if it failed, and the rows waiting to be sent. */
export interface UsageExportStatus {
  key: ProviderKeyStatus;
  last_success_at: string | null;
  last_error: string | null;
  last_error_at: string | null;
  pending: number;
}

/** GET /api/settings/schema -- who may write each settings key. */
export type SettingsSchema = Record<
  string,
  Record<string, { scope: "admin" | "user"; type: string }>
>;

export interface ProvidersStatus {
  providers: Record<string, ProviderKeyStatus>;
  breakers: TaskBreakerStatus[];
  usage_export: UsageExportStatus;
}

// --- Admin: users, who owns which account, rule sets ---

export interface AdminUser {
  id: string;
  email: string | null;
  display_name: string;
  role: "admin" | "user";
  disabled: boolean;
  is_owner: boolean;
  subjects: string[];
  account_count: number;
  dav_account_count: number;
  created_at: string;
  last_seen_at: string | null;
  /** A mailbox the person `parked_for` names set aside when they started over. */
  parked_for: string | null;
  parked_at: string | null;
}

/** One signed-in phone, person's browsers or machine client
 * (`GET /api/me/sign-ins`, `GET /api/admin/sign-ins`). */
export interface SignIn {
  id: string;
  user_id: string;
  kind: "phone" | "browser" | "machine";
  /** What a phone or client calls itself (`X-Device-Name`). */
  name: string | null;
  subject: string;
  first_seen_at: string;
  last_seen_at: string;
  revoked_at: string | null;
  /** The sign-in making this request. */
  current: boolean;
}

/** What an access key may do: `calendar:write` implies `calendar:read`,
 * `contacts:write` implies `contacts:read`. */
export type AccessScope =
  | "calendar:read"
  | "calendar:write"
  | "contacts:read"
  | "contacts:write";

export type AccessMode = "full" | "scoped";

/** `GET /api/me` `access`: a limit of null means every calendar or address book. */
export interface AccessSummary {
  mode: AccessMode;
  scopes: string[];
  calendar_write_ids: string[] | null;
  addressbook_write_ids: string[] | null;
}

/** One access key (`GET /api/admin/access-keys`, `GET /api/me/access-keys`).
 * The sign-in fields are null until the key has been used. */
export interface AccessKey {
  subject: string;
  label: string | null;
  user_id: string;
  user_display_name: string;
  access: AccessMode;
  scopes: string[];
  /** Writes only into these calendars; null: every calendar. */
  calendar_write_ids: string[] | null;
  /** Writes only into these address books; null: every address book. */
  addressbook_write_ids: string[] | null;
  created_at: string;
  sign_in_id: string | null;
  first_seen_at: string | null;
  last_seen_at: string | null;
  revoked_at: string | null;
  last_refusal_at: string | null;
}

/** `POST /api/admin/users/{id}/subjects`. */
export interface AddSubjectRequest {
  subject: string;
  label?: string | null;
  access: AccessMode;
  scopes?: AccessScope[];
  calendar_write_ids?: string[] | null;
  addressbook_write_ids?: string[] | null;
}

/** `PATCH /api/admin/users/{id}/subjects/{subject}`: only the fields sent change. */
export interface AccessKeyUpdateRequest {
  label?: string | null;
  access?: AccessMode;
  scopes?: AccessScope[];
  calendar_write_ids?: string[] | null;
  addressbook_write_ids?: string[] | null;
}

export interface SignOutResponse {
  revoked: number;
}

export interface AdminUserCreateRequest {
  subject: string;
  display_name: string;
  email?: string | null;
  role?: "admin" | "user";
}

export interface AdminUserUpdateRequest {
  display_name?: string;
  role?: "admin" | "user";
  disabled?: boolean;
}

/** A mail or DAV account as an admin sees it: name, owner and state only. */
export interface AdminAccountState {
  id: string;
  kind: "mail" | "dav";
  is_active: boolean;
  state: string;
  /** The kind of failure (sign_in_refused, host_unreachable, ...); never the server's own words. */
  error_class: string | null;
}

/** How one person's accounts are doing: what they are called stays with the person. */
export interface AdminPersonAccounts {
  user_id: string | null;
  /** Their mail waits for one of their devices to unlock it. */
  locked: boolean;
  accounts: AdminAccountState[];
}

/** How safe one person's mailbox is, in counts. */
export interface AdminUnlockState {
  user_id: string;
  /** `custody`: the server itself still holds a way in to their mail. */
  person: "new" | "custody" | "set_up";
  /** Ways in of their own that have shown they open. */
  ways_in: number;
}

/** What can be said about somebody's rules without opening them. */
export interface AdminRuleSet {
  user_id: string;
  display_name: string;
  /** Null for a user who has not opened Rules yet. */
  revision: number | null;
  changed_at: string | null;
  failed_runs: number;
}

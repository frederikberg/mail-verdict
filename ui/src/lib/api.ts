/**
 * REST API client for MailVerdict backend.
 *
 * Platform-agnostic: uses standard fetch, works in browser and React Native.
 */

import type { AiProvider, AiProviderUsage, SettingsChanges } from "@/types/ai-providers";
import type {
  AccountCreateRequest,
  AccountOrderResponse,
  AccountResponse,
  AlertBadgeResponse,
  AlertResponse,
  AlertUnseenCountResponse,
  AccountUpdateRequest,
  AdminPersonAccounts,
  AdminRuleSet,
  AdminUnlockState,
  AccessKey,
  AccessKeyUpdateRequest,
  AddSubjectRequest,
  AdminUser,
  AdminUserCreateRequest,
  AdminUserUpdateRequest,
  MeResponse,
  PushSubscriptionResponse,
  VapidPublicKeyResponse,
  AddressbookSummary,
  BulkActionRequest,
  BulkActionResponse,
  Calendar,
  CalendarCreateRequest,
  CalendarLinks,
  CalendarLinksUpdate,
  CalendarUpdateRequest,
  Contact,
  ContactCreateRequest,
  ContactGroupsResponse,
  ContactListResponse,
  ContactPhotoIndexResponse,
  ContactSearchHit,
  ContactUpdateRequest,
  DavAccountCreateRequest,
  DavAccountResponse,
  DavAccountUpdateRequest,
  EventCreateRequest,
  EventDeleteRequest,
  EventDeleteResponse,
  EventInstance,
  EventListResponse,
  EventRevertRequest,
  EventSearchResponse,
  EventUpdateRequest,
  FeedbackResponse,
  FolderCreateRequest,
  FolderOrderResponse,
  FolderPrefsUpdate,
  FolderResponse,
  Identity,
  ImageExceptionCreate,
  ImageExceptionResponse,
  SecretResponse,
  ImportInvitationRequest,
  Invitation,
  InvitationCountResponse,
  InvitationListResponse,
  MessageActionRequest,
  MessageActionResponse,
  MessageDetail,
  MessageListResponse,
  MessageLocation,
  MessageQuoteResponse,
  NotificationCountResponse,
  NotificationResponse,
  OrderCatchUpResponse,
  OrderDetachResponse,
  OrderDetail,
  OrderFileStatus,
  OrderKind,
  OrderListResponse,
  OrderUpdateRequest,
  OutboxCreateRequest,
  OutboxCreateResult,
  PendingSendResponse,
  PipelineDocument,
  PipelineHealthEntry,
  PipelineRevisionSummary,
  PipelineRunResponse,
  PipelineTestRequest,
  PipelineTestResponse,
  PipelineWriteRequest,
  QueuePatchRequest,
  QueueResponse,
  RespondRequest,
  SearchField,
  SearchResponse,
  SelectionSnapshotResponse,
  SemanticSearchResponse,
  SignIn,
  SignOutResponse,
  SpamReviewListResponse,
  StageCreateRequest,
  StageTypeOut,
  StageUpdateRequest,
  StatsResponse,
  ProvidersStatus,
  EmbeddingStatusResponse,
  SettingsSchema,
  SyncStatusResponse,
  ThreadResponse,
  UnifiedFolderOrderResponse,
  UnifiedFolderResponse,
  UnifiedViewResponse,
  UnsentMessageResponse,
  VerdictResponse,
} from "@/types/api";
import type {
  AdminAssistantUser,
  AdminAssistantUserUpdate,
  AssistantKeyStatus,
  AssistantNotes,
  AssistantNotesUpdate,
  AssistantState,
  AttachmentInfo,
  ChatCreateRequest,
  ChatDetail,
  ChatItem,
  ChatList,
  ChatSecret,
  ChatSummary,
  ItemAnswerRequest,
  ItemDetails,
  ItemsPage,
  MessageAccepted,
  MessageCreateRequest,
} from "@/types/assistant";
import type {
  AgentKey,
  ApprovalRequest,
  ApprovalState,
  OperatorView,
  OwnDevice,
  SetUpAnswer,
  StartOverNumbers,
  UnlockHistoryEntry,
  UnlockState,
  WaitingDevice,
} from "@/types/unlock";
import { calendarMonthQuery } from "@/lib/calendar-month-query";
import { isSignInFailure } from "@/lib/sign-in-failure";
import { requestedAppearance } from "@/lib/mail-appearance";
import { fetchWithAccess } from "@/lib/unlock/access";

const BASE_URL = "/api";

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
    /** The parsed error body, for a route that says more than `detail`. */
    public body?: unknown,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

interface RequestOptions extends RequestInit {
  /** Abort after this long; a timeout rejects like a network failure. */
  timeoutMs?: number;
}

/** The caller's signal, if any, aborted early once `timeoutMs` passes --
 * and `release` to stop the clock once the response has been read. */
function withTimeout(
  signal: AbortSignal | null | undefined, timeoutMs: number | undefined,
): { signal: AbortSignal | undefined; release: () => void } {
  if (timeoutMs === undefined) return { signal: signal ?? undefined, release: () => {} };
  const controller = new AbortController();
  const forward = () => controller.abort(signal?.reason);
  const timer = setTimeout(
    () => controller.abort(new DOMException("The request timed out", "TimeoutError")),
    timeoutMs,
  );
  if (signal) {
    if (signal.aborted) controller.abort(signal.reason);
    else signal.addEventListener("abort", forward, { once: true });
  }
  return {
    signal: controller.signal,
    release: () => {
      clearTimeout(timer);
      signal?.removeEventListener("abort", forward);
    },
  };
}

async function request<T>(path: string, options?: RequestOptions): Promise<T> {
  const { timeoutMs, ...init } = options ?? {};
  const timeout = withTimeout(init.signal, timeoutMs);
  try {
    return await send<T>(path, { ...init, signal: timeout.signal });
  } finally {
    timeout.release();
  }
}

const REAUTH_AT_KEY = "mailverdict:reauth-at";
const REAUTH_MIN_INTERVAL_MS = 15_000;

/** Reloads the page so the proxy signs the person in again. Returns false
 * (leaving the failure to surface as an error) when it already did so a
 * moment ago, so a login that cannot succeed does not reload forever. */
function reloadForSignIn(): boolean {
  if (typeof window === "undefined") return false;
  try {
    const last = Number(window.sessionStorage.getItem(REAUTH_AT_KEY) ?? 0);
    if (Date.now() - last < REAUTH_MIN_INTERVAL_MS) return false;
    window.sessionStorage.setItem(REAUTH_AT_KEY, String(Date.now()));
  } catch {
    // No sessionStorage: reload anyway, once per page load at worst.
  }
  window.location.reload();
  return true;
}

/** A change that waited for the server to be unlocked and gave up: it was
 * not carried out, and whoever sent it still has what they typed. */
const STILL_LOCKED = "the server is still starting. Try again in a moment.";

async function send<T>(path: string, init: RequestInit): Promise<T> {
  const isFormData = init.body instanceof FormData;
  const res = await fetchWithAccess(`${BASE_URL}${path}`, {
    headers: isFormData
      ? init.headers
      : { "Content-Type": "application/json", ...init.headers },
    ...init,
  });
  if (!res.ok && isSignInFailure(res) && reloadForSignIn()) {
    // The page is going away; nothing should react to this request.
    return new Promise<T>(() => {});
  }
  if (!res.ok) {
    const text = await res.text().catch(() => res.statusText);
    // FastAPI error bodies are `{"detail": "..."}` -- surface that string
    // directly rather than the raw JSON envelope, wherever it's parseable.
    let message = text;
    let body: unknown;
    try {
      body = JSON.parse(text);
      const detail = (body as { detail?: unknown } | null)?.detail;
      if (typeof detail === "string") message = detail;
    } catch {
      // Not JSON -- use the raw body as-is.
    }
    if (res.status === 423) message = STILL_LOCKED;
    throw new ApiError(res.status, message, body);
  }
  if (res.status === 204) return undefined as T;
  return res.json();
}

type QsValue = string | number | boolean | undefined | null | string[];

function qs(params: Record<string, QsValue>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null || value === "") continue;
    if (Array.isArray(value)) {
      // Repeated keys, e.g. folder_ids=a&folder_ids=b -- FastAPI's
      // list[...] Query param expects exactly this shape, not one
      // comma-joined value.
      for (const item of value) search.append(key, item);
    } else {
      search.append(key, String(value));
    }
  }
  const result = search.toString();
  return result ? `?${result}` : "";
}

/**
 * Asks a route whose question carries words of the person, addresses or a
 * position in a list that names something. It travels in the body: whatever is
 * in an address is kept by every proxy's log on the way.
 */
function ask<T>(
  path: string, question: Record<string, QsValue>, signal?: AbortSignal,
): Promise<T> {
  return request(path, { method: "POST", body: JSON.stringify(question), signal });
}

export const api = {
  accounts: {
    list(): Promise<AccountResponse[]> {
      return request("/accounts");
    },
    get(id: string): Promise<AccountResponse> {
      return request(`/accounts/${id}`);
    },
    create(data: AccountCreateRequest): Promise<AccountResponse> {
      return request("/accounts", {
        method: "POST",
        body: JSON.stringify(data),
      });
    },
    update(id: string, data: AccountUpdateRequest): Promise<AccountResponse> {
      return request(`/accounts/${id}`, {
        method: "PATCH",
        body: JSON.stringify(data),
      });
    },
    /** Permanently removes the account and its entire locally mirrored mailbox. */
    delete(id: string): Promise<void> {
      return request(`/accounts/${id}`, { method: "DELETE" });
    },
    syncStatus(id: string): Promise<SyncStatusResponse> {
      return request(`/accounts/${id}/sync-status`);
    },
    triggerSync(id: string): Promise<Record<string, string>> {
      return request(`/accounts/${id}/sync`, { method: "POST" });
    },
    setEmoji(id: string, emoji: string | null): Promise<{ emoji: string | null }> {
      return request(`/accounts/${id}/emoji`, {
        method: "PUT",
        body: JSON.stringify({ emoji }),
      });
    },
  },

  accountOrder: {
    get(): Promise<AccountOrderResponse> {
      return request("/account-order");
    },
    update(order: string[]): Promise<AccountOrderResponse> {
      return request("/account-order", {
        method: "PUT",
        body: JSON.stringify({ order }),
      });
    },
  },

  folders: {
    list(accountId: string): Promise<FolderResponse[]> {
      return request(`/accounts/${accountId}/folders`);
    },
    updatePrefs(
      folderId: string,
      data: FolderPrefsUpdate,
    ): Promise<FolderResponse> {
      return request(`/folders/${folderId}/prefs`, {
        method: "PATCH",
        body: JSON.stringify(data),
      });
    },
    create(
      accountId: string,
      data: FolderCreateRequest,
    ): Promise<FolderResponse> {
      return request(`/accounts/${accountId}/folders`, {
        method: "POST",
        body: JSON.stringify(data),
      });
    },
    /**
     * Destroys every message in the folder on the mail server. Irreversible.
     *
     * messageCount has to match what the server currently counts in the
     * folder, so the caller can only delete a folder whose contents it has
     * actually seen -- a mismatch comes back as a 409 naming the real count.
     */
    delete(folderId: string, messageCount: number): Promise<void> {
      const query = `?confirm_message_count=${messageCount}`;
      return request(`/folders/${folderId}${query}`, { method: "DELETE" });
    },
  },

  secrets: {
    list(): Promise<SecretResponse[]> {
      return request("/secrets");
    },
    put(name: string, value: string): Promise<{ name: string; created: boolean }> {
      return request("/secrets", {
        method: "PUT",
        body: JSON.stringify({ name, value }),
      });
    },
    delete(id: string): Promise<void> {
      return request(`/secrets/${id}`, { method: "DELETE" });
    },
  },
  imageExceptions: {
    list(accountId: string): Promise<ImageExceptionResponse[]> {
      return request(`/accounts/${accountId}/image-exceptions`);
    },
    create(
      accountId: string,
      data: ImageExceptionCreate,
    ): Promise<ImageExceptionResponse> {
      return request(`/accounts/${accountId}/image-exceptions`, {
        method: "POST",
        body: JSON.stringify(data),
      });
    },
    delete(accountId: string, exceptionId: string): Promise<void> {
      return request(`/accounts/${accountId}/image-exceptions/${exceptionId}`, {
        method: "DELETE",
      });
    },
    check(
      accountId: string,
      sender: string,
    ): Promise<{ allowed: boolean; matched_by: string | null }> {
      return ask(`/accounts/${accountId}/image-exceptions/check`, { sender });
    },
  },

  folderManagement: {
    getOrder(accountId: string): Promise<FolderOrderResponse> {
      return request(`/accounts/${accountId}/folder-order`);
    },
    updateOrder(
      accountId: string,
      order: string[],
    ): Promise<FolderOrderResponse> {
      return request(`/accounts/${accountId}/folder-order`, {
        method: "PUT",
        body: JSON.stringify({ order }),
      });
    },
  },

  mails: {
    list(params: {
      account_id: string;
      folder_id?: string;
      threaded?: boolean;
      is_seen?: boolean;
      before?: string;
      after?: string;
      around?: string;
      limit?: number;
    }): Promise<MessageListResponse> {
      const { account_id, ...rest } = params;
      return request(`/accounts/${account_id}/messages${qs(rest)}`);
    },

    /** Where a message is now -- cheap (no body), and follows a move made
     * in another mail client to the row that replaced it. */
    location(id: string): Promise<MessageLocation> {
      return request(`/messages/${id}/location`);
    },

    get(id: string, loadImages?: boolean): Promise<MessageDetail> {
      return request(
        `/messages/${id}${qs({ load_images: loadImages, appearance: requestedAppearance() })}`,
      );
    },

    thread(id: string): Promise<ThreadResponse> {
      return request(`/messages/${id}/thread${qs({ appearance: requestedAppearance() })}`);
    },

    action(
      id: string, body: MessageActionRequest, options?: { timeoutMs?: number },
    ): Promise<MessageActionResponse> {
      return request(`/messages/${id}/action`, {
        method: "POST",
        body: JSON.stringify(body),
        ...options,
      });
    },

    attachmentUrl(messageId: string, attachmentId: string): string {
      return `${BASE_URL}/messages/${messageId}/attachments/${attachmentId}`;
    },

    /** The message's RFC822 source as a .eml download. */
    rawUrl(messageId: string): string {
      return `${BASE_URL}/messages/${messageId}/raw`;
    },

    /** The message's body as safe-to-send HTML, for a reply or forward quote. */
    quote(id: string, options: { keepInlineImages?: boolean } = {}): Promise<MessageQuoteResponse> {
      return request(`/messages/${id}/quote${options.keepInlineImages ? "?keep_inline_images=true" : ""}`);
    },
  },

  verdicts: {
    get(mailId: string): Promise<VerdictResponse | null> {
      return request<VerdictResponse>(`/mails/${mailId}/verdict`).catch(
        (err) => {
          if (err instanceof ApiError && err.status === 404) return null;
          throw err;
        },
      );
    },

    list(params?: {
      account_id?: string;
      mail_id?: string;
      limit?: number;
    }): Promise<VerdictResponse[]> {
      return request(`/verdicts${qs(params ?? {})}`);
    },

    feedback(
      mailId: string,
      accountId: string,
      isSpam: boolean,
    ): Promise<FeedbackResponse> {
      return request(
        `/mails/${mailId}/feedback${qs({ account_id: accountId })}`,
        {
          method: "POST",
          body: JSON.stringify({ is_spam: isSpam }),
        },
      );
    },

    /** Every message currently classified spam with no user ruling yet,
     * across every account and folder, newest verdict first. */
    spamReview(params?: {
      before?: string;
      limit?: number;
    }): Promise<SpamReviewListResponse> {
      return request(`/verdicts/spam-review${qs(params ?? {})}`);
    },
  },

  outbox: {
    /**
     * Sends or saves a draft. Multipart when attachments are present so the
     * server can stream files straight into outbox_attachments without an
     * orphaned-upload lifecycle; JSON otherwise.
     *
     * A send with a nonzero undo window comes back as a PendingSendResponse
     * instead of an OutboxResponse -- not yet in outbox at all. Callers
     * distinguish the two by the presence of send_after.
     */
    create(data: OutboxCreateRequest, attachments?: File[]): Promise<OutboxCreateResult> {
      if (!attachments || attachments.length === 0) {
        return request("/outbox", {
          method: "POST",
          body: JSON.stringify(data),
        });
      }
      const form = new FormData();
      form.append("data", JSON.stringify(data));
      for (const file of attachments) {
        form.append("attachments", file, file.name);
      }
      return request("/outbox", { method: "POST", body: form });
    },

    /** Sends still inside their undo window, for the undo banner. */
    listPending(params: { account_id?: string }): Promise<PendingSendResponse[]> {
      return request(`/outbox/pending${qs(params)}`);
    },

    /** Cancels a send still inside its undo window. Throws (via request's
     * own non-2xx handling) once it's too late -- already sent, or
     * already cancelled. */
    cancelPending(id: string): Promise<void> {
      return request(`/outbox/pending/${id}/cancel`, { method: "POST" });
    },

    /** One staged send's attachment content -- still served after the
     * send is cancelled, which is when Undo fetches it to reopen with. */
    async pendingAttachment(pendingId: string, attachmentId: string): Promise<Blob> {
      const res = await fetchWithAccess(
        `${BASE_URL}/outbox/pending/${pendingId}/attachments/${attachmentId}`,
      );
      if (!res.ok) throw new ApiError(res.status, res.statusText);
      return res.blob();
    },

    /** One message that was given up, to open it in a composer again. */
    unsent(id: string): Promise<UnsentMessageResponse> {
      return request(`/outbox/${id}`);
    },

    async unsentAttachment(id: string, attachmentId: string): Promise<Blob> {
      const res = await fetchWithAccess(`${BASE_URL}/outbox/${id}/attachments/${attachmentId}`);
      if (!res.ok) throw new ApiError(res.status, res.statusText);
      return res.blob();
    },
  },

  me: {
    get(): Promise<MeResponse> {
      return request("/me");
    },
    revokeSignIn(id: string): Promise<SignIn> {
      return request(`/me/sign-ins/${id}/revoke`, { method: "POST" });
    },
    accessKeys(): Promise<AccessKey[]> {
      return request("/me/access-keys");
    },
  },

  /** Setting up, devices, the Mail Key: docs/unlock.md. */
  unlock: {
    state(): Promise<UnlockState> {
      return request("/unlock/state");
    },
    setUp(label: string): Promise<SetUpAnswer> {
      return request("/unlock/setup", {
        method: "POST",
        body: JSON.stringify({ kind: "browser", label }),
      });
    },
    ask(label: string, visit: boolean): Promise<ApprovalRequest> {
      return request("/unlock/approvals", {
        method: "POST",
        body: JSON.stringify({ kind: "browser", label, visit }),
      });
    },
    asked(id: string): Promise<{ state: ApprovalState }> {
      return request(`/unlock/approvals/${id}`);
    },
    withdraw(id: string): Promise<void> {
      return request(`/unlock/approvals/${id}`, { method: "DELETE" });
    },
    letInByMailKey(mailKey: string, label: string, visit: boolean): Promise<SetUpAnswer> {
      return request("/unlock/devices", {
        method: "POST",
        body: JSON.stringify({ mail_key: mailKey, kind: "browser", label, visit }),
      });
    },
    whatStartingOverMeans(): Promise<StartOverNumbers> {
      return request("/unlock/start-over");
    },
    startOver(): Promise<{ user_id: string }> {
      return request("/unlock/start-over", {
        method: "POST",
        body: JSON.stringify({ confirm: true }),
      });
    },
    /** With its Mail Key, or with what this browser still holds. */
    openParked(id: string, mailKey?: string): Promise<void> {
      return request(`/unlock/parked/${id}/open`, {
        method: "POST",
        body: JSON.stringify(mailKey === undefined ? {} : { mail_key: mailKey }),
      });
    },
    waiting(): Promise<WaitingDevice[]> {
      return request("/unlock/approvals");
    },
    approve(id: string, digits: string): Promise<void> {
      return request(`/unlock/approvals/${id}/approve`, {
        method: "POST",
        body: JSON.stringify({ digits }),
      });
    },
    refuse(id: string): Promise<void> {
      return request(`/unlock/approvals/${id}/refuse`, { method: "POST" });
    },
    devices(): Promise<OwnDevice[]> {
      return request("/unlock/devices");
    },
    renameDevice(id: string, label: string): Promise<void> {
      return request(`/unlock/devices/${id}`, {
        method: "PATCH",
        body: JSON.stringify({ label }),
      });
    },
    removeDevice(id: string): Promise<void> {
      return request(`/unlock/devices/${id}`, { method: "DELETE" });
    },
    changeAllLocks(remove: string[]): Promise<void> {
      return request("/unlock/locks/change", {
        method: "POST",
        body: JSON.stringify({ remove }),
      });
    },
    signOut(): Promise<void> {
      return request("/unlock/sign-out", { method: "POST" });
    },
    newMailKey(): Promise<{ mail_key: string }> {
      return request("/unlock/mail-key", { method: "POST", body: "{}" });
    },
    proveMailKey(mailKey: string): Promise<{ proven: boolean }> {
      return request("/unlock/mail-key/prove", {
        method: "POST",
        body: JSON.stringify({ mail_key: mailKey }),
      });
    },
    agentKeys(): Promise<AgentKey[]> {
      return request("/unlock/agent-keys");
    },
    newAgentKey(subject: string): Promise<{ id: string; agent_key: string }> {
      return request("/unlock/agent-keys", {
        method: "POST",
        body: JSON.stringify({ subject }),
      });
    },
    removeAgentKey(id: string): Promise<void> {
      return request(`/unlock/agent-keys/${id}`, { method: "DELETE" });
    },
    /** The monthly check that this browser's way in still opens. */
    drill(): Promise<{ opens: boolean }> {
      return request("/unlock/proof", {
        method: "POST",
        body: JSON.stringify({ purpose: "drill" }),
      });
    },
    history(): Promise<UnlockHistoryEntry[]> {
      return request("/unlock/history");
    },
    operatorView(): Promise<OperatorView> {
      return request("/unlock/operator-view");
    },
  },

  aiProviders: {
    mine(): Promise<AiProvider[]> {
      return request("/me/ai-providers");
    },
    answer(answers: Record<string, boolean>): Promise<AiProvider[]> {
      return request("/me/ai-providers", { method: "PUT", body: JSON.stringify({ answers }) });
    },
  },

  admin: {
    aiProviderUsage(): Promise<AiProviderUsage[]> {
      return request("/admin/ai-providers");
    },
    previewAiProviderUsage(changes: SettingsChanges): Promise<AiProviderUsage[]> {
      return request("/admin/ai-providers/preview", {
        method: "POST",
        body: JSON.stringify({ changes }),
      });
    },
    users(): Promise<AdminUser[]> {
      return request("/admin/users");
    },
    createUser(data: AdminUserCreateRequest): Promise<AdminUser> {
      return request("/admin/users", { method: "POST", body: JSON.stringify(data) });
    },
    updateUser(id: string, data: AdminUserUpdateRequest): Promise<AdminUser> {
      return request(`/admin/users/${id}`, { method: "PATCH", body: JSON.stringify(data) });
    },
    /** 409 while archived mail of theirs exists only here, unless it goes too. */
    removeUser(id: string, withArchive: boolean): Promise<void> {
      return request(`/admin/users/${id}${withArchive ? "?with_archive=true" : ""}`, {
        method: "DELETE",
      });
    },
    accounts(): Promise<AdminPersonAccounts[]> {
      return request("/admin/accounts");
    },
    unlock(): Promise<AdminUnlockState[]> {
      return request("/admin/unlock");
    },
    ruleSets(): Promise<AdminRuleSet[]> {
      return request("/admin/pipeline/overview");
    },
    signIns(filter: { userId?: string; kind?: SignIn["kind"] } = {}): Promise<SignIn[]> {
      const params = new URLSearchParams();
      if (filter.userId) params.set("user_id", filter.userId);
      if (filter.kind) params.set("kind", filter.kind);
      const query = params.toString();
      return request(`/admin/sign-ins${query ? `?${query}` : ""}`);
    },
    revokeSignIn(id: string): Promise<SignIn> {
      return request(`/admin/sign-ins/${id}/revoke`, { method: "POST" });
    },
    signOutUser(userId: string): Promise<SignOutResponse> {
      return request(`/admin/users/${userId}/sign-out`, { method: "POST" });
    },
    accessKeys(): Promise<AccessKey[]> {
      return request("/admin/access-keys");
    },
    addSubject(userId: string, data: AddSubjectRequest): Promise<AdminUser> {
      return request(`/admin/users/${userId}/subjects`, {
        method: "POST",
        body: JSON.stringify(data),
      });
    },
    updateAccessKey(
      userId: string,
      subject: string,
      data: AccessKeyUpdateRequest,
    ): Promise<AccessKey> {
      return request(`/admin/users/${userId}/subjects/${encodeURIComponent(subject)}`, {
        method: "PATCH",
        body: JSON.stringify(data),
      });
    },
    removeSubject(userId: string, subject: string): Promise<AdminUser> {
      return request(`/admin/users/${userId}/subjects/${encodeURIComponent(subject)}`, {
        method: "DELETE",
      });
    },
  },

  stats: {
    get(accountId?: string): Promise<StatsResponse> {
      return request(`/stats${qs({ account_id: accountId })}`);
    },
  },

  search: {
    // signal is the query's own -- without it, changing the query text,
    // scope or date range while a prior search is still in flight cannot
    // cancel that request, only ignore its result once it lands.
    query(
      params: {
        q: string;
        account_id?: string;
        folder_ids?: string[];
        fields?: SearchField[];
        before?: string;
        limit?: number;
        received_after?: string;
        received_before?: string;
        is_seen?: boolean;
      },
      signal?: AbortSignal,
    ): Promise<SearchResponse> {
      return ask("/search", params, signal);
    },
    /** Single-page: the tiering bounds the result set naturally, so there
     * is no limit/before to page with here. */
    semantic(
      params: {
        q: string;
        account_id?: string;
        folder_ids?: string[];
        received_after?: string;
        received_before?: string;
      },
      signal?: AbortSignal,
    ): Promise<SemanticSearchResponse> {
      return ask("/embeddings/search", params, signal);
    },
    /** Coverage of the configured embedding model. */
    embeddingStatus(): Promise<EmbeddingStatusResponse> {
      return request("/embeddings/status");
    },
    /** Queue every in-scope message that lacks a current-model embedding. */
    embeddingBackfill(): Promise<EmbeddingStatusResponse> {
      return request("/embeddings/backfill", { method: "POST" });
    },
  },

  settings: {
    getAll(): Promise<Record<string, Record<string, unknown>>> {
      return request("/settings");
    },
    get(category: string): Promise<Record<string, unknown>> {
      return request(`/settings/${category}`);
    },
    providers(): Promise<ProvidersStatus> {
      return request("/settings/providers");
    },
    schema(): Promise<SettingsSchema> {
      return request("/settings/schema");
    },
    update(
      category: string,
      data: Record<string, unknown>,
    ): Promise<Record<string, unknown>> {
      return request(`/settings/${category}`, {
        method: "PUT",
        body: JSON.stringify({ data }),
        // A change saved just before a reload or a closed tab still arrives.
        keepalive: true,
      });
    },
    import(
      data: Record<string, Record<string, unknown>>,
    ): Promise<Record<string, Record<string, unknown>>> {
      return request("/settings/import", {
        method: "POST",
        body: JSON.stringify({ data }),
      });
    },
  },

  messages: {
    bulkAction(
      accountId: string,
      body: BulkActionRequest,
      options?: { timeoutMs?: number },
    ): Promise<BulkActionResponse> {
      return request(`/accounts/${accountId}/messages/bulk-action`, {
        method: "POST",
        body: JSON.stringify(body),
        ...options,
      });
    },

    /** Mints a "select all matching" snapshot: an instant and a count from
     * one statement, so a following bulk-action's scope can carry the
     * instant back without the two ever disagreeing. */
    selection(
      accountId: string,
      params: { folder_id: string; filter?: "unread" | "all" },
    ): Promise<SelectionSnapshotResponse> {
      return request(`/accounts/${accountId}/messages/selection${qs(params)}`);
    },
  },

  unified: {
    folders(): Promise<UnifiedFolderResponse[]> {
      return request("/unified/folders");
    },
    mails(params: {
      folder_name: string;
      threaded?: boolean;
      is_seen?: boolean;
      before?: string;
      after?: string;
      around?: string;
      limit?: number;
    }): Promise<MessageListResponse> {
      return ask("/unified/mails", params);
    },
    createView(data: { name: string; emoji?: string | null }): Promise<UnifiedViewResponse> {
      return request("/unified/views", { method: "POST", body: JSON.stringify(data) });
    },
    updateView(
      viewId: string,
      data: { name?: string; emoji?: string | null },
    ): Promise<UnifiedViewResponse> {
      return request(`/unified/views/${viewId}`, {
        method: "PATCH",
        body: JSON.stringify(data),
      });
    },
    deleteView(viewId: string): Promise<void> {
      return request(`/unified/views/${viewId}`, { method: "DELETE" });
    },
    getFolderOrder(): Promise<UnifiedFolderOrderResponse> {
      return request("/unified/folder-order");
    },
    setFolderOrder(order: string[]): Promise<UnifiedFolderOrderResponse> {
      return request("/unified/folder-order", {
        method: "PUT",
        body: JSON.stringify({ order }),
      });
    },
  },

  notifications: {
    list(
      accountId: string,
      params?: { unacknowledged_only?: boolean; limit?: number },
    ): Promise<NotificationResponse[]> {
      return request(`/accounts/${accountId}/notifications${qs(params ?? {})}`);
    },
    unacknowledgedCount(accountId: string): Promise<NotificationCountResponse> {
      return request(`/accounts/${accountId}/notifications/unacknowledged-count`);
    },
    acknowledge(accountId: string, notificationId: number): Promise<void> {
      return request(`/accounts/${accountId}/notifications/${notificationId}/ack`, {
        method: "POST",
      });
    },
    acknowledgeAll(accountId: string): Promise<void> {
      return request(`/accounts/${accountId}/notifications/ack-all`, {
        method: "POST",
      });
    },
  },

  alerts: {
    // folderIds null means unrestricted -- the same convention
    // useEffectiveAlertFolderIds itself uses -- and is sent as no filter
    // at all. A non-null list, even empty, sets folder_scoped so the
    // server applies it rather than reading an empty folder_ids the same
    // way as an omitted one.
    list(
      limit: number, folderIds: string[] | null, unseenOnly?: boolean,
    ): Promise<AlertResponse[]> {
      return request(
        `/alerts${qs({
          limit, folder_ids: folderIds ?? undefined, folder_scoped: folderIds !== null,
          unseen_only: unseenOnly,
        })}`,
      );
    },
    unseenCount(folderIds: string[] | null): Promise<AlertUnseenCountResponse> {
      return request(
        `/alerts/unseen-count${qs({ folder_ids: folderIds ?? undefined, folder_scoped: folderIds !== null })}`,
      );
    },
    // A registered device's badge follows its own folder scope; otherwise
    // folderIds is sent the same way list() sends it.
    badge(
      scope: { subscriptionId: string } | { folderIds: string[] | null },
    ): Promise<AlertBadgeResponse> {
      if ("subscriptionId" in scope) {
        return request(`/alerts/badge${qs({ subscription_id: scope.subscriptionId })}`);
      }
      return request(
        `/alerts/badge${qs({
          folder_ids: scope.folderIds ?? undefined, folder_scoped: scope.folderIds !== null,
        })}`,
      );
    },
    dismiss(alertId: string): Promise<void> {
      return request(`/alerts/${alertId}/dismiss`, { method: "POST" });
    },
    // No kinds dismisses every kind.
    dismissAll(kinds?: string[]): Promise<void> {
      return request(`/alerts/dismiss-all${qs({ kind: kinds })}`, { method: "POST" });
    },
    /** The caller's alerts among `ids` that still exist, dismissed or not
     * -- every kind, the calendar kinds the bell never lists included. */
    lookup(ids: string[]): Promise<AlertResponse[]> {
      return request("/alerts/lookup", { method: "POST", body: JSON.stringify({ ids }) });
    },
    vapidPublicKey(): Promise<VapidPublicKeyResponse> {
      return request("/alerts/vapid-public-key");
    },
    listSubscriptions(): Promise<PushSubscriptionResponse[]> {
      return request("/alerts/subscriptions");
    },
    registerSubscription(data: {
      endpoint: string;
      keys: { p256dh: string; auth: string };
      label?: string | null;
      /** The browser's IANA zone, for all-day reminder times. */
      time_zone?: string;
    }): Promise<PushSubscriptionResponse> {
      return request("/alerts/subscriptions", {
        method: "POST",
        body: JSON.stringify(data),
      });
    },
    updateSubscription(
      subscriptionId: string,
      data: {
        alert_folder_ids?: string[] | null;
        reminders_enabled?: boolean;
        invitations_enabled?: boolean;
        label?: string | null;
        muted_channels?: string[];
        /** The browser's IANA zone, when it changed. */
        time_zone?: string;
      },
    ): Promise<PushSubscriptionResponse> {
      return request(`/alerts/subscriptions/${subscriptionId}`, {
        method: "PATCH",
        body: JSON.stringify(data),
      });
    },
    deleteSubscription(subscriptionId: string): Promise<void> {
      return request(`/alerts/subscriptions/${subscriptionId}`, { method: "DELETE" });
    },
  },

  health(): Promise<{
    status: string;
    dependencies: Record<string, unknown>;
  }> {
    return request("/health");
  },

  pipeline: {
    get(): Promise<PipelineDocument> {
      return request("/pipeline");
    },
    replace(data: PipelineWriteRequest): Promise<PipelineDocument> {
      return request("/pipeline", { method: "PUT", body: JSON.stringify(data) });
    },
    stageTypes(): Promise<StageTypeOut[]> {
      return request("/pipeline/stage-types");
    },
    createStage(data: StageCreateRequest): Promise<PipelineDocument> {
      return request("/pipeline/stages", {
        method: "POST",
        body: JSON.stringify(data),
      });
    },
    updateStage(
      stageId: string,
      data: StageUpdateRequest,
    ): Promise<PipelineDocument> {
      return request(`/pipeline/stages/${stageId}`, {
        method: "PATCH",
        body: JSON.stringify(data),
      });
    },
    deleteStage(stageId: string, baseRevision?: number): Promise<PipelineDocument> {
      return request(
        `/pipeline/stages/${stageId}${qs({ base_revision: baseRevision })}`,
        { method: "DELETE" },
      );
    },
    reorderStages(
      order: string[],
      baseRevision?: number,
    ): Promise<PipelineDocument> {
      return request("/pipeline/stages/reorder", {
        method: "POST",
        body: JSON.stringify({ order, base_revision: baseRevision }),
      });
    },
    revisions(): Promise<PipelineRevisionSummary[]> {
      return request("/pipeline/revisions");
    },
    restoreRevision(revision: number): Promise<PipelineDocument> {
      return request(`/pipeline/revisions/${revision}/restore`, {
        method: "POST",
      });
    },
    /** One resolution entry per stage per account it applies to. */
    health(): Promise<PipelineHealthEntry[]> {
      return request("/pipeline/health");
    },
    /** Dry-run the whole pipeline against an existing message -- nothing applied or persisted. */
    test(data: PipelineTestRequest): Promise<PipelineTestResponse> {
      return request("/pipeline/test", {
        method: "POST",
        body: JSON.stringify(data),
      });
    },
    testStage(
      stageId: string,
      data: PipelineTestRequest,
    ): Promise<Record<string, unknown>> {
      return request(`/pipeline/stages/${stageId}/test`, {
        method: "POST",
        body: JSON.stringify(data),
      });
    },
  },

  queues: {
    list(): Promise<QueueResponse[]> {
      return request("/queues");
    },
    get(name: string): Promise<QueueResponse> {
      return request(`/queues/${name}`);
    },
    patch(name: string, data: QueuePatchRequest): Promise<QueueResponse> {
      return request(`/queues/${name}`, {
        method: "PATCH",
        body: JSON.stringify(data),
      });
    },
  },

  runs: {
    list(params: {
      status?: string;
      account_id?: string;
      limit?: number;
      offset?: number;
    }): Promise<PipelineRunResponse[]> {
      return request(`/runs${qs(params)}`);
    },
    get(id: string): Promise<PipelineRunResponse> {
      return request(`/runs/${id}`);
    },
    retry(id: string): Promise<PipelineRunResponse> {
      return request(`/runs/${id}/retry`, { method: "POST" });
    },
    /** "Why did this message get that treatment" -- every run for one message. */
    forMail(mailId: string): Promise<PipelineRunResponse[]> {
      return request(`/mails/${mailId}/runs`);
    },
  },

  identities: {
    list(accountId?: string): Promise<Identity[]> {
      return request(`/identities${qs({ account_id: accountId })}`);
    },
    create(data: {
      account_id: string;
      address: string;
      display_name?: string;
      is_default?: boolean;
    }): Promise<Identity> {
      return request("/identities", { method: "POST", body: JSON.stringify(data) });
    },
    update(
      id: string,
      data: { display_name?: string; is_default?: boolean },
    ): Promise<Identity> {
      return request(`/identities/${id}`, { method: "PATCH", body: JSON.stringify(data) });
    },
    delete(id: string): Promise<void> {
      return request(`/identities/${id}`, { method: "DELETE" });
    },
  },

  davAccounts: {
    list(): Promise<DavAccountResponse[]> {
      return request("/dav-accounts");
    },
    get(id: string): Promise<DavAccountResponse> {
      return request(`/dav-accounts/${id}`);
    },
    create(data: DavAccountCreateRequest): Promise<DavAccountResponse> {
      return request("/dav-accounts", { method: "POST", body: JSON.stringify(data) });
    },
    update(id: string, data: DavAccountUpdateRequest): Promise<DavAccountResponse> {
      return request(`/dav-accounts/${id}`, { method: "PATCH", body: JSON.stringify(data) });
    },
    delete(id: string): Promise<void> {
      return request(`/dav-accounts/${id}`, { method: "DELETE" });
    },
    triggerSync(id: string): Promise<Record<string, string>> {
      return request(`/dav-accounts/${id}/sync`, { method: "POST" });
    },
  },

  calendars: {
    list(): Promise<Calendar[]> {
      return request("/calendars");
    },
    create(data: CalendarCreateRequest): Promise<Calendar> {
      return request("/calendars", { method: "POST", body: JSON.stringify(data) });
    },
    update(id: string, data: CalendarUpdateRequest): Promise<Calendar> {
      return request(`/calendars/${id}`, { method: "PATCH", body: JSON.stringify(data) });
    },
    /**
     * Destroys every event in the calendar on the mail server. Irreversible.
     *
     * eventCount has to match what the server currently counts in the
     * calendar, so the caller can only delete one whose contents it has
     * actually seen -- a mismatch comes back as a 409 naming the real count.
     */
    delete(id: string, eventCount: number): Promise<void> {
      const query = `?confirm_event_count=${eventCount}`;
      return request(`/calendars/${id}${query}`, { method: "DELETE" });
    },
    links: {
      get(): Promise<CalendarLinks> {
        return request("/calendar/links");
      },
      update(data: CalendarLinksUpdate): Promise<CalendarLinks> {
        return request("/calendar/links", { method: "PUT", body: JSON.stringify(data) });
      },
    },
  },

  events: {
    /** One calendar-month chunk, e.g. "2026-09" in the browser's own zone
     * (`calendarMonthQuery`), across every visible calendar unless
     * `calendars` narrows it. Omitting `calendars` means "all visible". */
    /** `signal` is the query's own -- a month chunk whose row has scrolled
     * out of view keeps a browser connection until it completes otherwise,
     * and six of those are all the connections there are. */
    list(
      params: { month: string; calendars?: string[] }, signal?: AbortSignal,
    ): Promise<EventListResponse> {
      return request(
        `/calendar/events${qs(calendarMonthQuery(params.month, params.calendars))}`,
        { signal },
      );
    },
    get(objectId: string, recurrenceId?: string): Promise<EventInstance> {
      return request(`/calendar/events/${objectId}${qs({ recurrence_id: recurrenceId })}`);
    },
    create(data: EventCreateRequest): Promise<EventInstance> {
      return request("/calendar/events", { method: "POST", body: JSON.stringify(data) });
    },
    update(objectId: string, data: EventUpdateRequest): Promise<EventInstance> {
      return request(`/calendar/events/${objectId}`, {
        method: "PATCH",
        body: JSON.stringify(data),
      });
    },
    /** `undefined` from a server that answers 204 with no body. */
    delete(objectId: string, data?: EventDeleteRequest): Promise<EventDeleteResponse | undefined> {
      return request(`/calendar/events/${objectId}`, {
        method: "DELETE",
        body: data ? JSON.stringify(data) : undefined,
      });
    },
    respond(objectId: string, data: RespondRequest): Promise<EventInstance> {
      return request(`/calendar/events/${objectId}/respond`, {
        method: "POST",
        body: JSON.stringify(data),
      });
    },
    /** Drops one occurrence's stored exception, so it follows its series
     * again; an occurrence without one is answered as it is. */
    revert(objectId: string, recurrenceId: string, data: EventRevertRequest): Promise<EventInstance> {
      return request(
        `/calendar/events/${objectId}/occurrences/${encodeURIComponent(recurrenceId)}/revert`,
        { method: "POST", body: JSON.stringify(data) },
      );
    },
    /** Events matching `q` in every calendar the list covers, hidden ones
     * included, in the server's order (upcoming, then past). */
    search(
      params: { q?: string; attendee?: string[]; limit?: number; cursor?: string | null },
      signal?: AbortSignal,
    ): Promise<EventSearchResponse> {
      return ask("/calendar/events/search", params, signal);
    },
  },

  invitations: {
    /** Everything that waits for an answer, set-aside and spam items
     * included and flagged. */
    list(): Promise<InvitationListResponse> {
      return request("/calendar/invitations");
    },
    count(): Promise<InvitationCountResponse> {
      return request("/calendar/invitations/count");
    },
    /** "Not now" (or back), stored per person; answers the new count. */
    setAside(items: string[], setAside: boolean): Promise<InvitationCountResponse> {
      return request("/calendar/invitations/set-aside", {
        method: "POST",
        body: JSON.stringify({ items, set_aside: setAside }),
      });
    },
    get(messageId: string): Promise<Invitation> {
      return request(`/calendar/invitations/${messageId}`);
    },
    import(messageId: string, data: ImportInvitationRequest): Promise<Invitation> {
      return request(`/calendar/invitations/${messageId}/import`, {
        method: "POST",
        body: JSON.stringify(data),
      });
    },
  },

  addressbooks: {
    list(): Promise<AddressbookSummary[]> {
      return request("/addressbooks");
    },
  },

  contacts: {
    list(params?: {
      addressbook_id?: string;
      q?: string;
      group?: string;
      limit?: number;
      cursor?: string;
    }): Promise<ContactListResponse> {
      return ask("/contacts/list", params ?? {});
    },
    get(id: string): Promise<Contact> {
      return request(`/contacts/${id}`);
    },
    /** Every group the address book's own contacts are actually in --
     * CATEGORIES on a card, and a `KIND:group` card's own members -- for
     * the groups filter beside the address-book filter. Scoped to
     * `addressbookId` when given, the whole mirror otherwise. */
    groups(addressbookId?: string): Promise<ContactGroupsResponse> {
      return request(`/contacts/groups${qs({ addressbook_id: addressbookId })}`);
    },
    /** One row per email address, so a person with several addresses is
     * several choices in the compose autocomplete -- followed by people
     * mailed with who are not contacts (`source: "recent"`). */
    search(q: string): Promise<ContactSearchHit[]> {
      return ask("/contacts/search", { q, recent: true });
    },
    /** The one contact carrying this address, or null -- what a sender's
     * avatar/name lookup resolves against. */
    resolveByEmail(email: string): Promise<Contact | null> {
      return ask("/contacts/resolve", { email });
    },
    /** The whole address book's sender-avatar photos in one request --
     * what a mail or search list reads from, never fetched per row.
     * `accountId` gates a `kind="url"` photo through that account's own
     * remote-content allowlist; omit it where no one account applies. */
    photoIndex(accountId?: string | null): Promise<ContactPhotoIndexResponse> {
      return request(`/contacts/photo-index${qs({ account_id: accountId ?? undefined })}`);
    },
    create(data: ContactCreateRequest): Promise<Contact> {
      return request("/contacts", { method: "POST", body: JSON.stringify(data) });
    },
    update(id: string, data: ContactUpdateRequest): Promise<Contact> {
      return request(`/contacts/${id}`, { method: "PATCH", body: JSON.stringify(data) });
    },
    delete(id: string): Promise<void> {
      return request(`/contacts/${id}`, { method: "DELETE" });
    },
  },

  orders: {
    /** Newest activity first, hidden until an order has its first
     * AI-written text. */
    list(params?: {
      state?: "all" | "open";
      /** One kind, or everything including `other` when omitted. */
      kind?: OrderKind;
      /** `activity` (default): last mail or file first. `event`: the
       * tickets timeline's order, latest `timeline_date` first. */
      sort?: "activity" | "event";
      before?: string;
      limit?: number;
      /** Favorites in any state. */
      favorites?: boolean;
      /** Every word must match, in any order, typos tolerated. */
      q?: string;
    }): Promise<OrderListResponse> {
      return ask("/orders/list", params ?? {});
    },
    update(id: string, patch: OrderUpdateRequest): Promise<OrderDetail> {
      return request(`/orders/${id}`, {
        method: "PATCH",
        body: JSON.stringify(patch),
      });
    },
    get(id: string): Promise<OrderDetail> {
      return request(`/orders/${id}`);
    },
    delete(id: string): Promise<void> {
      return request(`/orders/${id}`, { method: "DELETE" });
    },
    /** Enqueues a fresh write call over the order's own mails. */
    rewrite(id: string): Promise<void> {
      return request(`/orders/${id}/rewrite`, { method: "POST" });
    },
    /** Moves every mail and number of `id` into `into` and deletes `id`. */
    merge(id: string, into: string): Promise<OrderDetail> {
      return request(`/orders/${id}/merge`, {
        method: "POST",
        body: JSON.stringify({ into }),
      });
    },
    /** Removes one mail from its order, or moves it to another --
     * `mailKey` is the mail's OrderMail.key (order_mails.id), not its
     * durable msg_key. Never re-bundled automatically either way. */
    detachMail(orderId: string, mailKey: string, moveTo?: string | null): Promise<OrderDetachResponse> {
      return request(`/orders/${orderId}/mails/${mailKey}/detach`, {
        method: "POST",
        body: JSON.stringify({ move_to: moveTo ?? null }),
      });
    },
    /** Adds a file by hand; answers 202 as soon as the bytes are stored.
     * Without `orderId` the pipeline decides which entry it belongs to. */
    uploadFile(file: File, orderId?: string): Promise<OrderFileStatus> {
      const form = new FormData();
      form.append("file", file, file.name);
      if (orderId) form.append("order_id", orderId);
      return request("/orders/files", { method: "POST", body: form, timeoutMs: 120_000 });
    },
    fileStatus(fileId: string): Promise<OrderFileStatus> {
      return request(`/orders/files/${fileId}`);
    },
    deleteFile(orderId: string, fileId: string): Promise<void> {
      return request(`/orders/${orderId}/files/${fileId}`, { method: "DELETE" });
    },
    catchUp(params: {
      account_id: string;
      days: number;
      dry_run: boolean;
    }): Promise<OrderCatchUpResponse> {
      return request("/orders/catch-up", {
        method: "POST",
        body: JSON.stringify(params),
      });
    },
  },

  assistant: {
    state(): Promise<AssistantState> {
      return request("/assistant");
    },
    chats(params: { q?: string; cursor?: string; limit?: number } = {}): Promise<ChatList> {
      return ask("/assistant/chats/list", params);
    },
    /** The only request besides `setSecret` that may carry a secret's value
     * (`secrets`). The caller builds the body from the key fields at the
     * moment of sending and keeps no copy. */
    createChat(data: ChatCreateRequest): Promise<ChatDetail> {
      return request("/assistant/chats", { method: "POST", body: JSON.stringify(data) });
    },
    chat(chatId: string): Promise<ChatDetail> {
      return request(`/assistant/chats/${chatId}`);
    },
    rename(chatId: string, title: string): Promise<ChatSummary> {
      return request(`/assistant/chats/${chatId}`, { method: "PATCH", body: JSON.stringify({ title }) });
    },
    deleteChat(chatId: string): Promise<void> {
      return request(`/assistant/chats/${chatId}`, { method: "DELETE" });
    },
    items(
      chatId: string,
      params: { since_version?: number; before_seq?: number; limit?: number } = {},
      signal?: AbortSignal,
    ): Promise<ItemsPage> {
      return request(`/assistant/chats/${chatId}/items${qs(params)}`, { signal });
    },
    send(chatId: string, data: MessageCreateRequest): Promise<MessageAccepted> {
      return request(`/assistant/chats/${chatId}/messages`, { method: "POST", body: JSON.stringify(data) });
    },
    stop(chatId: string): Promise<ChatSummary> {
      return request(`/assistant/chats/${chatId}/stop`, { method: "POST" });
    },
    compact(chatId: string): Promise<ChatSummary> {
      return request(`/assistant/chats/${chatId}/compact`, { method: "POST" });
    },
    answer(chatId: string, itemId: string, data: ItemAnswerRequest): Promise<ChatItem> {
      return request(`/assistant/chats/${chatId}/items/${itemId}/answer`, {
        method: "POST",
        body: JSON.stringify(data),
      });
    },
    undo(chatId: string, itemId: string, rowIds: string[] | null): Promise<ChatItem> {
      return request(`/assistant/chats/${chatId}/items/${itemId}/undo`, {
        method: "POST",
        body: JSON.stringify({ row_ids: rowIds }),
      });
    },
    details(chatId: string, itemId: string): Promise<ItemDetails> {
      return request(`/assistant/chats/${chatId}/items/${itemId}/details`);
    },
    upload(chatId: string, file: File): Promise<AttachmentInfo> {
      const form = new FormData();
      form.append("file", file, file.name);
      return request(`/assistant/chats/${chatId}/attachments`, { method: "POST", body: form, timeoutMs: 120_000 });
    },
    attachmentUrl(chatId: string, attachmentId: string): string {
      return `${BASE_URL}/assistant/chats/${chatId}/attachments/${attachmentId}`;
    },
    secrets(chatId: string): Promise<ChatSecret[]> {
      return request(`/assistant/chats/${chatId}/secrets`);
    },
    /** The second request that carries a secret's value. */
    setSecret(chatId: string, name: string, value: string): Promise<ChatSecret> {
      return request(`/assistant/chats/${chatId}/secrets`, {
        method: "PUT",
        body: JSON.stringify({ name, value }),
      });
    },
    removeSecret(chatId: string, name: string): Promise<void> {
      return request(`/assistant/chats/${chatId}/secrets/remove`, {
        method: "POST",
        body: JSON.stringify({ name }),
      });
    },
    notes(): Promise<AssistantNotes> {
      return request("/assistant/notes");
    },
    saveNotes(update: AssistantNotesUpdate): Promise<AssistantNotes> {
      return request("/assistant/notes", { method: "PUT", body: JSON.stringify(update) });
    },
    adminUsers(): Promise<AdminAssistantUser[]> {
      return request("/admin/assistant/users");
    },
    updateAdminUser(userId: string, data: AdminAssistantUserUpdate): Promise<AdminAssistantUser> {
      return request(`/admin/assistant/users/${userId}`, { method: "PATCH", body: JSON.stringify(data) });
    },
    saveOwnKey(key: string): Promise<AssistantKeyStatus> {
      return request("/me/assistant-key", { method: "PUT", body: JSON.stringify({ key }) });
    },
    clearOwnKey(): Promise<AssistantKeyStatus> {
      return request("/me/assistant-key", { method: "DELETE" });
    },
  },
};

/**
 * One item of every kind the contract defines, shaped exactly as the server
 * sends them, for tests. Each is typed against the wire types, so a shape
 * that drifts from types/assistant.ts fails the type check.
 */

import type {
  ActivityItem,
  AssistantTextItem,
  ChatItem,
  Chip,
  ConfirmationItem,
  ConnectionTestItem,
  KnownChatItem,
  NoticeItem,
  ReceiptItem,
  RuleProposalItem,
  SecretRequestItem,
  SendPreviewItem,
  SummaryDividerItem,
  UserMessageItem,
} from "@/types/assistant";

const CHAT = "00000000-0000-4000-8000-000000000001";
const AT = "2026-12-11T14:02:00+00:00";

let counter = 0;
function base(seq: number, version = seq) {
  counter += 1;
  return {
    id: `00000000-0000-4000-8000-${String(counter).padStart(12, "0")}`,
    chat_id: CHAT,
    seq,
    version,
    run_id: null,
    created_at: AT,
    updated_at: AT,
    fallback_text: `item ${seq}`,
  };
}

export const mailChip: Chip = {
  kind: "mail",
  id: "10000000-0000-4000-8000-000000000001",
  label: "Climbing on Saturday?",
  detail: "Lena · Thu 10 Dec",
  account_id: "20000000-0000-4000-8000-000000000001",
  folder_id: "30000000-0000-4000-8000-000000000001",
  date: AT,
};

export const eventChip: Chip = {
  kind: "event",
  id: "40000000-0000-4000-8000-000000000001",
  label: "Climbing with Lena",
  collection_id: "50000000-0000-4000-8000-000000000001",
  starts_at: "2026-12-12T10:00:00+00:00",
  ends_at: "2026-12-12T12:00:00+00:00",
  all_day: false,
  color: "#2563eb",
};

export function userMessage(seq: number): UserMessageItem {
  return { ...base(seq), kind: "user_message", text: "File the hosting invoice.", chips: [mailChip] };
}

export function assistantText(seq: number, text = "I moved [[chip:0]] to Receipts."): AssistantTextItem {
  return { ...base(seq), kind: "assistant_text", text, chips: [mailChip], sources: [mailChip], streaming: false };
}

export function activity(seq: number): ActivityItem {
  return {
    ...base(seq),
    kind: "activity",
    state: "done",
    summary: "Looked at 14 mails and your calendar",
    steps: [{ id: "s1", sentence: "Searched your mail for invoice", state: "done", chips: [mailChip] }],
  };
}

export function receipt(seq: number): ReceiptItem {
  return {
    ...base(seq),
    kind: "receipt",
    rows: [
      {
        id: "60000000-0000-4000-8000-000000000001",
        icon: "move",
        sentence: "Moved Invoice 2026-1204 to Receipts",
        chips: [mailChip],
        status: "ok",
        at: AT,
        can_undo: true,
      },
    ],
  };
}

export function confirmation(seq: number): ConfirmationItem {
  return {
    ...base(seq),
    kind: "confirmation",
    state: "open",
    title: "4 changes",
    selectable: true,
    rows: [
      { id: "70000000-0000-4000-8000-000000000001", sentence: "Move 23 mails to Archive", chips: [mailChip], total_count: 23 },
      {
        id: "70000000-0000-4000-8000-000000000002",
        sentence: "Change Dentist",
        changes: [{ label: "Time", before: "Thu 14:00", after: "Fri 10:00" }],
      },
    ],
    warnings: [{ code: "guests_notified", level: "caution", text: "Anna and Tom are told by mail." }],
    actions: [
      { id: "approve", label: "Do all 2", style: "primary" },
      { id: "approve_selected", label: "Do the ticked ones" },
      { id: "decline", label: "None" },
    ],
    expires_at: "2026-12-12T14:02:00+00:00",
  };
}

export function sendPreview(seq: number): SendPreviewItem {
  return {
    ...base(seq),
    kind: "send_preview",
    state: "open",
    account_id: "20000000-0000-4000-8000-000000000001",
    draft_message_id: "10000000-0000-4000-8000-000000000009",
    from_identity: {
      identity_id: "80000000-0000-4000-8000-000000000001",
      account_id: "20000000-0000-4000-8000-000000000001",
      address: "sam@example.com",
    },
    to: [{ address: "tom@example.org", known: false }],
    subject: "Fwd: Your ticket",
    body_text: "Hi Tom, here is the ticket.",
    warnings: [{ code: "unknown_recipient", level: "caution", text: "Not in your contacts, and you have never written to this address." }],
    actions: [
      { id: "send", label: "Send", style: "primary" },
      { id: "edit", label: "Edit" },
      { id: "keep", label: "Keep as draft" },
    ],
  };
}

export function ruleProposal(seq: number): RuleProposalItem {
  return {
    ...base(seq),
    kind: "rule_proposal",
    state: "open",
    title: "New rule: Release Notes to Newsletters",
    rules: [
      {
        change: "added",
        stage_id: "r1",
        name: "Release Notes to Newsletters",
        sentence_after: "If sender is news@releases.example, move to Newsletters and mark read",
      },
    ],
    test: { sample_size: 100, matched_before: 0, matched_after: 6, examples: [mailChip], catches_origin: true },
    warnings: [{ code: "permanent_delete", level: "danger", text: "Deletes matching mail for good.", stage_id: "r1" }],
    actions: [
      { id: "accept", label: "Accept", style: "primary" },
      { id: "decline", label: "Decline" },
    ],
  };
}

export function secretRequest(seq: number): SecretRequestItem {
  return {
    ...base(seq),
    kind: "secret_request",
    state: "open",
    prompt: "Enter the app password you just made",
    secret_name: "password",
    field_label: "App password",
    actions: [{ id: "cancel", label: "Cancel" }],
  };
}

export function connectionTest(seq: number): ConnectionTestItem {
  return {
    ...base(seq),
    kind: "connection_test",
    state: "passed",
    title: "Connection test",
    rows: [
      { id: "incoming", label: "Incoming mail", host: "imap.gmail.com", status: "ok", text: "Signed in" },
      { id: "outgoing", label: "Outgoing mail", host: "smtp.gmail.com", status: "unchecked", text: "Checked when you send your first mail" },
    ],
    folders_synced: 3,
    folders_total: 12,
  };
}

export function summaryDivider(seq: number): SummaryDividerItem {
  return {
    ...base(seq),
    kind: "summary_divider",
    text: "Earlier messages were summarised to keep this chat quick.",
    note: "The assistant may ask again about details from before this point.",
    summary: "The person asked about invoices.",
  };
}

export function notice(seq: number): NoticeItem {
  return {
    ...base(seq),
    kind: "notice",
    level: "info",
    code: "step_limit",
    text: "This is taking long. Continue?",
    actions: [
      { id: "continue", label: "Continue", style: "primary" },
      { id: "stop", label: "Stop" },
    ],
  };
}

/** An item of a kind added to the server after this client was built. */
export function unknownKind(seq: number): ChatItem {
  return { ...base(seq), kind: "poll", fallback_text: "A poll: lunch at 12 or 13?" } as ChatItem;
}

/** One item of every known kind, in transcript order. */
export function everyKnownKind(): KnownChatItem[] {
  return [
    userMessage(1),
    activity(2),
    assistantText(3),
    receipt(4),
    confirmation(5),
    sendPreview(6),
    ruleProposal(7),
    secretRequest(8),
    connectionTest(9),
    summaryDivider(10),
    notice(11),
  ];
}

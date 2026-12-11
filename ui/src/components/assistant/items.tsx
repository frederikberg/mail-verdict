"use client";

/**
 * One transcript item, drawn from its payload. Every sentence, label,
 * button and warning on these cards is the server's, written from the call
 * it made or is about to make; the client adds only the frame, the icons
 * and the words for a state. The model's own words appear in exactly one
 * place, `assistant_text`, as restricted Markdown. An item of a kind this
 * client does not know is drawn as its `fallback_text`.
 */

import { memo, useEffect, useMemo, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import {
  Archive,
  Ban,
  Bell,
  CalendarDays,
  Check,
  ChevronRight,
  CircleDashed,
  FileText,
  Filter,
  Flag,
  Folder,
  Globe,
  KeyRound,
  Loader2,
  Mail,
  MailOpen,
  Minus,
  Package,
  PenLine,
  Plug,
  Send,
  Settings2,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
  StickyNote,
  Tag,
  Trash2,
  Undo2,
  UserRound,
  X,
  type LucideIcon,
} from "lucide-react";

import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { AssistantChip, ChipRow } from "@/components/assistant/chip";
import { useChatContext } from "@/components/assistant/chat-context";
import {
  ActionButtons,
  AnsweredLine,
  CardFrame,
  TechnicalDetails,
  Warnings,
  hasDanger,
} from "@/components/assistant/card-parts";
import { SaveKeyField } from "@/components/assistant/key-field";
import { RuleDiff } from "@/components/assistant/rule-diff";
import { useItemAnswer, useReceiptUndo } from "@/hooks/use-assistant-actions";
import { useToast } from "@/hooks/use-toast";
import { api, ApiError } from "@/lib/api";
import { safeWebUrl } from "@/lib/assistant/chips";
import { linkLabel } from "@/lib/assistant/link-label";
import { lineChips, receiptLines, sentenceAfterWindow, undoDeadline, type ReceiptLine } from "@/lib/assistant/receipts";
import { isKnownItem, sendAnswer, sendStateWords, senderKey } from "@/lib/assistant/items";
import { withoutIds } from "@/lib/assistant/markdown";
import { inlineChipIndices, renderMarkdown } from "@/lib/assistant/markdown-render";
import { diffWords, type WordPart } from "@/lib/assistant/word-diff";
import { formatMoment } from "@/lib/format";
import { cn } from "@/lib/utils";
import type {
  ActivityItem,
  AssistantTextItem,
  ChatItem,
  Chip,
  ConfirmationItem,
  ConnectionTestItem,
  NoticeItem,
  ReceiptItem,
  ReceiptRow,
  RuleProposalItem,
  RuleProposalRule,
  SecretRequestItem,
  SendPreviewItem,
  SendRecipient,
  SummaryDividerItem,
  UserMessageItem,
} from "@/types/assistant";

export const ItemView = memo(function ItemView({ item }: { item: ChatItem }) {
  if (!isKnownItem(item)) return <FallbackItem text={item.fallback_text} />;
  switch (item.kind) {
    case "user_message":
      return <UserMessage item={item} />;
    case "assistant_text":
      return <AssistantText item={item} />;
    case "activity":
      return <Activity item={item} />;
    case "receipt":
      return <Receipt item={item} />;
    case "confirmation":
      return <Confirmation item={item} />;
    case "send_preview":
      return <SendPreview item={item} />;
    case "rule_proposal":
      return <RuleProposal item={item} />;
    case "secret_request":
      return <SecretRequest item={item} />;
    case "connection_test":
      return <ConnectionTest item={item} />;
    case "summary_divider":
      return <SummaryDivider item={item} />;
    case "notice":
      return <Notice item={item} />;
  }
});

function FallbackItem({ text }: { text: string }) {
  return <p className="whitespace-pre-wrap break-words text-sm text-muted-foreground">{text}</p>;
}

function UserMessage({ item }: { item: UserMessageItem }) {
  const { chatId } = useChatContext();
  return (
    <div className="flex justify-end">
      <div className="flex max-w-[85%] flex-col gap-1.5 rounded-2xl rounded-br-sm bg-primary/10 px-3 py-2 text-sm">
        {(item.chips?.length ?? 0) > 0 && <ChipRow chips={item.chips!} />}
        <p className="whitespace-pre-wrap break-words">{item.text}</p>
        {(item.attachments?.length ?? 0) > 0 && (
          <div className="flex flex-wrap gap-1">
            {item.attachments!.map((file, i) =>
              chatId && file.id ? (
                <a
                  key={file.id}
                  href={api.assistant.attachmentUrl(chatId, file.id)}
                  download={file.filename}
                  className="inline-flex items-center gap-1 rounded-md border bg-background px-1.5 py-0.5 text-xs hover:bg-accent"
                >
                  <FileText className="h-3 w-3" />
                  {file.filename}
                </a>
              ) : (
                <span key={i} className="inline-flex items-center gap-1 rounded-md border px-1.5 py-0.5 text-xs">
                  <FileText className="h-3 w-3" />
                  {file.filename}
                </span>
              ),
            )}
          </div>
        )}
      </div>
    </div>
  );
}

/** A link in the assistant's text, with the address it goes to shown
 * beside the words, so where it leads is visible before it is opened. */
function TextLink({ href, children }: { href: string; children: React.ReactNode }) {
  const shown = linkLabel(href);
  return (
    <a href={href} target="_blank" rel="noopener noreferrer" title={href} className="text-primary underline underline-offset-2">
      {children}
      <span className="ml-1 break-all text-xs text-muted-foreground no-underline">({shown})</span>
    </a>
  );
}

function sourcesWords(sources: readonly Chip[]): string {
  const n = sources.length;
  const allMail = sources.every((c) => c.kind === "mail" || c.kind === "thread");
  return allMail ? `From ${n} mail${n === 1 ? "" : "s"}` : `From ${n} source${n === 1 ? "" : "s"}`;
}

function AssistantText({ item }: { item: AssistantTextItem }) {
  const chips = item.chips ?? [];
  const [showSources, setShowSources] = useState(false);
  const body = useMemo(
    () =>
      renderMarkdown(item.text, {
        chip: (index, key) => (chips[index] ? <AssistantChip key={key} chip={chips[index]} /> : null),
        link: (href, children, key) => (
          <TextLink key={key} href={href}>
            {children}
          </TextLink>
        ),
      }),
    // `chips` is the item's own array: it changes exactly when the item does.
    [item.text, item.chips],
  );
  const placed = useMemo(() => inlineChipIndices(item.text), [item.text]);
  const unplaced = chips.filter((_, i) => !placed.has(i));
  const sources = item.sources ?? [];
  return (
    <div className="flex min-w-0 flex-col gap-1.5 text-sm">
      <div className="flex min-w-0 flex-col gap-2 break-words leading-relaxed [&_li]:my-0.5">
        {body}
        {item.streaming && (
          <span aria-label="Still writing" className="inline-block h-3 w-1.5 animate-pulse rounded-sm bg-foreground/50" />
        )}
      </div>
      {unplaced.length > 0 && <ChipRow chips={unplaced} />}
      {sources.length > 0 && !item.streaming && (
        <div className="text-xs text-muted-foreground">
          <button
            type="button"
            className="inline-flex items-center gap-1 hover:text-foreground"
            aria-expanded={showSources}
            onClick={() => setShowSources((v) => !v)}
          >
            {sourcesWords(sources)}
            <ChevronRight className={cn("h-3 w-3 transition-transform", showSources && "rotate-90")} />
          </button>
          {showSources && (
            <div className="mt-1">
              <ChipRow chips={sources} max={sources.length} />
            </div>
          )}
        </div>
      )}
      <TechnicalDetails itemId={item.id} />
    </div>
  );
}

function Activity({ item }: { item: ActivityItem }) {
  const [open, setOpen] = useState(false);
  const steps = item.steps ?? [];
  const external = steps.some((s) => s.external);
  const running = item.state === "running";
  return (
    <div className="flex flex-col gap-1 text-xs text-muted-foreground">
      <button
        type="button"
        className="inline-flex max-w-full items-center gap-1.5 self-start rounded-md py-0.5 text-left hover:text-foreground disabled:hover:text-muted-foreground"
        aria-expanded={open}
        disabled={steps.length === 0}
        onClick={() => setOpen((v) => !v)}
      >
        {running ? (
          <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin" />
        ) : (
          <Sparkles className="h-3.5 w-3.5 shrink-0" />
        )}
        <span className={cn("min-w-0", item.state === "failed" && "text-destructive")}>
          {item.summary}
          {item.state === "failed" && <FailedMark />}
        </span>
        {external && (
          <Globe aria-label="Something was sent outside this server" className="h-3.5 w-3.5 shrink-0 text-amber-600" />
        )}
        {steps.length > 0 && (
          <ChevronRight className={cn("h-3 w-3 shrink-0 transition-transform", open && "rotate-90")} />
        )}
      </button>
      {open && (
        <ol className="ml-5 flex flex-col gap-1 border-l pl-3">
          {steps.map((step) => (
            <li key={step.id} className="flex flex-wrap items-center gap-1">
              {step.external && (
                <span className="inline-flex items-center gap-0.5 text-amber-700 dark:text-amber-400" title="This step sent what it names to a service outside this server">
                  <Globe className="h-3 w-3" />
                  <span className="sr-only">Sent outside this server:</span>
                </span>
              )}
              <span className={cn(step.state === "failed" && "text-destructive")}>
                {step.sentence}
                {step.state === "failed" && <FailedMark />}
                {step.state === "failed" && step.error && <span className="font-normal">: {step.error}</span>}
              </span>
              {(step.chips?.length ?? 0) > 0 && <ChipRow chips={step.chips!} />}
            </li>
          ))}
        </ol>
      )}
      <TechnicalDetails itemId={item.id} />
    </div>
  );
}

/** Said after a step's sentence when the step did not work: the sentence
 * names what it was doing, and red alone does not say that it failed. */
function FailedMark() {
  return <span className="font-medium"> · did not work</span>;
}

const RECEIPT_ICONS: Record<string, LucideIcon> = {
  move: Archive,
  flag: Flag,
  tag: Tag,
  read: MailOpen,
  draft: PenLine,
  send: Send,
  folder: Folder,
  event: CalendarDays,
  contact: UserRound,
  order: Package,
  rule: Filter,
  note: StickyNote,
  account: Plug,
  setting: Settings2,
  spam: ShieldAlert,
  delete: Trash2,
};

/** Whether `deadline` (epoch milliseconds) is still ahead; re-renders once
 * when it passes. Null is a deadline that never comes. */
function useBefore(deadline: number | null): boolean {
  const [, setTick] = useState(0);
  useEffect(() => {
    if (deadline === null) return;
    const left = deadline - Date.now();
    if (left <= 0) return;
    const timer = setTimeout(() => setTick((n) => n + 1), left + 50);
    return () => clearTimeout(timer);
  }, [deadline]);
  return deadline === null || deadline > Date.now();
}

function Receipt({ item }: { item: ReceiptItem }) {
  const { chatId } = useChatContext();
  const { undo, pendingLine } = useReceiptUndo(chatId, item.id);
  const lines = useMemo(() => receiptLines(item.rows), [item.rows]);
  return (
    <div className="flex flex-col gap-1">
      <ul className="flex flex-col divide-y rounded-lg border text-sm">
        {lines.map((line) => (
          <ReceiptLineView
            key={line.rows[0].id}
            line={line}
            pending={pendingLine}
            onUndo={(rows) => void undo(rows, line.rows[0].id)}
          />
        ))}
      </ul>
      <TechnicalDetails itemId={item.id} />
    </div>
  );
}

function ReceiptLineView({
  line,
  pending,
  onUndo,
}: {
  line: ReceiptLine;
  pending: string | null;
  onUndo: (rows: readonly ReceiptRow[]) => void;
}) {
  const [unfolded, setUnfolded] = useState(false);
  const first = line.rows[0];
  const last = line.rows[line.rows.length - 1];
  const folded = line.rows.length > 1;
  const windowOpen = useBefore(folded ? null : undoDeadline(first));
  const Icon = RECEIPT_ICONS[first.icon ?? "other"] ?? Check;
  const failed = first.status === "failed";
  const undone = line.rows.every((r) => r.status === "undone");
  const undoable = windowOpen ? line.rows.filter((r) => r.can_undo && r.status !== "undone") : [];
  const key = first.id;
  return (
    <li data-status={first.status} className="flex items-start gap-2 px-3 py-2">
      <span
        className={cn(
          "mt-0.5 flex h-5 w-5 shrink-0 items-center justify-center rounded-full",
          failed
            ? "bg-red-600/15 text-red-700 dark:text-red-300"
            : first.status === "ok"
              ? "bg-green-600/15 text-green-700 dark:text-green-300"
              : "bg-muted text-muted-foreground",
        )}
      >
        {failed ? <X className="h-3 w-3" /> : <Icon className="h-3 w-3" />}
      </span>
      <div className="flex min-w-0 flex-1 flex-col gap-1">
        <span className={cn("break-words", failed && "text-red-800 dark:text-red-200", undone && "text-muted-foreground line-through")}>
          {windowOpen ? line.sentence : sentenceAfterWindow(line.sentence)}
        </span>
        {!folded && (first.chips?.length ?? 0) > 0 && <ChipRow chips={first.chips!} />}
        {folded && unfolded && <ChipRow chips={lineChips(line)} max={line.rows.length} />}
        {failed && first.error && <span className="text-xs text-red-700 dark:text-red-300">{first.error}</span>}
        <span className="flex flex-wrap items-center gap-x-2 text-xs text-muted-foreground">
          <span>{formatMoment(last.at)}</span>
          {folded && (
            <button
              type="button"
              className="inline-flex items-center gap-0.5 hover:text-foreground"
              aria-expanded={unfolded}
              onClick={() => setUnfolded((v) => !v)}
            >
              {unfolded ? "Hide them" : `Show all ${line.rows.length}`}
              <ChevronRight className={cn("h-3 w-3 transition-transform", unfolded && "rotate-90")} />
            </button>
          )}
          {undone && <span>Undone</span>}
          {undoable.length > 0 && (
            <button
              type="button"
              className="inline-flex items-center gap-1 text-primary hover:underline disabled:opacity-50"
              disabled={pending !== null}
              onClick={() => onUndo(undoable)}
            >
              {pending === key ? <Loader2 className="h-3 w-3 animate-spin" /> : <Undo2 className="h-3 w-3" />}
              {folded && undoable.length < line.rows.length ? `Undo ${undoable.length}` : "Undo"}
            </button>
          )}
        </span>
      </div>
    </li>
  );
}

function waitingStateWords(state: string, noun: "change" | "send" | "rule"): string {
  switch (state) {
    case "approved":
      return "Done";
    case "partly_approved":
      return "Done in part";
    case "declined":
      return noun === "send" ? "Not sent" : "Not done";
    case "expired":
      return noun === "send" ? "Not answered in time. Nothing was sent." : "Not answered in time. Nothing was changed.";
    default:
      return "";
  }
}

function Confirmation({ item }: { item: ConfirmationItem }) {
  const { chatId } = useChatContext();
  const { answer, pending } = useItemAnswer(chatId, item.id);
  const open = item.state === "open";
  const [unticked, setUnticked] = useState<ReadonlySet<string>>(new Set());
  const selectable = !!item.selectable && open;
  const ticked = item.rows.filter((r) => !unticked.has(r.id)).map((r) => r.id);
  // A single change's title is its row's sentence: said once.
  const single = item.rows.length === 1 && item.rows[0].sentence === item.title;

  const press = (decision: string) =>
    void answer(decision === "approve_selected" ? { decision, row_ids: ticked } : { decision });

  return (
    <CardFrame
      open={open}
      danger={hasDanger(item.warnings)}
      icon={<ShieldCheck className="h-3.5 w-3.5" />}
      kicker={open ? `Waiting for you${item.rows.length > 1 ? ` · ${item.rows.length} changes` : ""}` : waitingStateWords(item.state, "change")}
      testId="assistant-confirmation"
    >
      {!single && <p className="font-medium">{item.title}</p>}
      <ul className="flex flex-col gap-2">
        {item.rows.map((row) => (
          <li key={row.id} className="flex items-start gap-2">
            {selectable && (
              <Checkbox
                className="mt-0.5"
                aria-label={`Include: ${row.sentence}`}
                checked={!unticked.has(row.id)}
                onCheckedChange={(checked: boolean) =>
                  setUnticked((prev) => {
                    const next = new Set(prev);
                    if (checked) next.delete(row.id);
                    else next.add(row.id);
                    return next;
                  })
                }
              />
            )}
            {!open && row.outcome && <OutcomeMark outcome={row.outcome} />}
            <div className="flex min-w-0 flex-1 flex-col gap-1">
              <span className={cn("break-words", single && "font-medium", selectable && unticked.has(row.id) && "text-muted-foreground line-through")}>
                {row.sentence}
              </span>
              {((row.chips?.length ?? 0) > 0 || (row.total_count ?? 1) > (row.chips?.length ?? 0)) && (
                <ChipRow chips={row.chips ?? []} total={row.total_count} />
              )}
              {(row.changes ?? []).map((change, i) => (
                <span key={i} className="text-xs">
                  <span className="text-muted-foreground">{change.label}: </span>
                  {change.before != null && <span className="line-through decoration-red-500/60">{change.before}</span>}
                  {change.before != null && change.after != null && <span className="text-muted-foreground"> becomes </span>}
                  {change.after != null ? <span className="font-medium">{change.after}</span> : <span className="text-muted-foreground"> removed</span>}
                </span>
              ))}
              {row.outcome_text && <span className="text-xs text-muted-foreground">{row.outcome_text}</span>}
            </div>
          </li>
        ))}
      </ul>
      <Warnings warnings={item.warnings} />
      {open && (
        <ActionButtons
          actions={item.actions}
          pending={pending}
          onPress={press}
          disabledIds={ticked.length === 0 ? new Set(["approve_selected"]) : undefined}
        />
      )}
      {open && item.expires_at && <p className="text-xs text-muted-foreground">Waits until {formatMoment(item.expires_at)}</p>}
      <AnsweredLine answer={item.answer} />
      <TechnicalDetails itemId={item.id} />
    </CardFrame>
  );
}

function OutcomeMark({ outcome }: { outcome: string }) {
  switch (outcome) {
    case "done":
      return <Check aria-label="Done" className="mt-0.5 h-4 w-4 shrink-0 text-green-600" />;
    case "failed":
      return <X aria-label="Failed" className="mt-0.5 h-4 w-4 shrink-0 text-red-600" />;
    case "skipped":
      return <Minus aria-label="Left alone" className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground" />;
    case "declined":
      return <Ban aria-label="Not done" className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground" />;
    default:
      return <CircleDashed aria-hidden className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground" />;
  }
}

function Recipients({ label, people }: { label: string; people: readonly SendRecipient[] | undefined }) {
  if (!people || people.length === 0) return null;
  return (
    <div className="flex gap-2">
      <span className="w-14 shrink-0 text-muted-foreground">{label}</span>
      <span className="flex min-w-0 flex-wrap gap-x-2 gap-y-0.5">
        {people.map((p, i) => (
          <span
            key={`${p.address}-${i}`}
            className={cn("break-all", p.known === false && "rounded bg-amber-500/15 px-1 text-amber-900 dark:text-amber-200")}
            title={p.known === false ? "Not in your contacts, and you have never written to this address" : undefined}
          >
            {p.name ? `${p.name} <${p.address}>` : p.address}
            {p.known === false && <span className="sr-only"> (not in your contacts, never written to)</span>}
          </span>
        ))}
      </span>
    </div>
  );
}

function SendPreview({ item }: { item: SendPreviewItem }) {
  const { chatId } = useChatContext();
  const router = useRouter();
  const { push } = useToast();
  const { answer, pending } = useItemAnswer(chatId, item.id);
  const open = item.state === "open";
  const options = item.from_options ?? [];
  const [fromKey, setFromKey] = useState(senderKey(item.from_identity));
  const [cancelling, setCancelling] = useState(false);
  // Cancelled from this card: the item itself keeps saying it was sent.
  const [cancelled, setCancelled] = useState(false);
  const cancelBusyRef = useRef(false);
  const from = options.find((o) => senderKey(o) === fromKey) ?? item.from_identity;

  const press = async (decision: string) => {
    const done = await answer(sendAnswer(decision, fromKey, item.from_identity));
    if (done && decision === "edit" && item.draft_message_id) {
      router.push(`/?message=${encodeURIComponent(item.draft_message_id)}`);
    }
  };

  const undoable = item.state === "sent" && !!item.outbox_id && !!item.undo_send_until;
  const undoWindowOpen = useBefore(undoable ? new Date(item.undo_send_until!).getTime() : 0) && undoable;

  return (
    <CardFrame
      open={open}
      danger={hasDanger(item.warnings)}
      icon={<Mail className="h-3.5 w-3.5" />}
      kicker={open ? "Waiting for you · send" : sendStateWords(cancelled ? "cancelled" : item.state)}
      testId="assistant-send-preview"
    >
      <div className="flex flex-col gap-1">
        <div className="flex items-center gap-2">
          <span className="w-14 shrink-0 text-muted-foreground">From</span>
          {open && options.length > 1 ? (
            <select
              aria-label="Send from"
              className="min-w-0 flex-1 rounded-md border bg-background px-1.5 py-0.5"
              value={fromKey}
              onChange={(e) => setFromKey(e.target.value)}
            >
              {options.map((o) => (
                <option key={senderKey(o)} value={senderKey(o)}>
                  {o.name ? `${o.name} <${o.address}>` : o.address}
                </option>
              ))}
            </select>
          ) : (
            <span className="break-all">{from.name ? `${from.name} <${from.address}>` : from.address}</span>
          )}
        </div>
        <Recipients label="To" people={item.to} />
        <Recipients label="Cc" people={item.cc} />
        <Recipients label="Bcc" people={item.bcc} />
        <div className="flex gap-2">
          <span className="w-14 shrink-0 text-muted-foreground">Subject</span>
          <span className="break-words font-medium">{item.subject}</span>
        </div>
        {item.in_reply_to && (
          <div className="flex gap-2">
            <span className="w-14 shrink-0 text-muted-foreground">Reply to</span>
            <AssistantChip chip={item.in_reply_to} />
          </div>
        )}
      </div>
      <div className="whitespace-pre-wrap break-words rounded-md border bg-background px-3 py-2">{item.body_text}</div>
      {(item.attachments?.length ?? 0) > 0 && (
        <div className="flex flex-wrap items-center gap-1">
          <span className="text-muted-foreground">Attached</span>
          {item.attachments!.map((file, i) => (
            <span key={i} className="inline-flex items-center gap-1 rounded-md border px-1.5 py-0.5 text-xs">
              <FileText className="h-3 w-3" />
              {file.filename}
            </span>
          ))}
        </div>
      )}
      <Warnings warnings={item.warnings} />
      {open && <ActionButtons actions={item.actions} pending={pending} onPress={(id) => void press(id)} />}
      {undoWindowOpen && !cancelled && (
        <div>
          <Button
            size="sm"
            variant="outline"
            disabled={cancelling}
            onClick={() => {
              if (cancelBusyRef.current) return;
              cancelBusyRef.current = true;
              setCancelling(true);
              api.outbox
                .cancelPending(item.outbox_id!)
                .then(() => {
                  setCancelled(true);
                  push("Sending cancelled", "success");
                })
                .catch((err: Error) =>
                  // 404 is a send that has already left.
                  err instanceof ApiError && err.status === 404
                    ? push("Too late: it was already sent.", "error")
                    : push(`Could not cancel: ${err.message}`, "error"),
                )
                .finally(() => {
                  cancelBusyRef.current = false;
                  setCancelling(false);
                });
            }}
          >
            <Undo2 className="mr-1 h-3.5 w-3.5" />
            Undo send
          </Button>
        </div>
      )}
      <AnsweredLine answer={item.answer} />
      <TechnicalDetails itemId={item.id} />
    </CardFrame>
  );
}

function Marked({ parts, tone }: { parts: WordPart[]; tone: "before" | "after" }) {
  return (
    <>
      {parts.map((part, i) =>
        part.changed ? (
          <mark
            key={i}
            className={cn("rounded-sm text-inherit", tone === "before" ? "bg-red-500/25" : "bg-green-500/30")}
          >
            {part.text}
          </mark>
        ) : (
          <span key={i}>{part.text}</span>
        ),
      )}
    </>
  );
}

const CHANGE_LABEL: Record<string, string> = {
  added: "New",
  changed: "Changed",
  moved: "Moved",
  removed: "Removed",
};

function ProposalRule({ rule, details }: { rule: RuleProposalRule; details: boolean }) {
  const label = CHANGE_LABEL[rule.change];
  const both = rule.sentence_before && rule.sentence_after && rule.sentence_before !== rule.sentence_after;
  const diff = useMemo(
    () => (both ? diffWords(rule.sentence_before!, rule.sentence_after!) : null),
    [both, rule.sentence_before, rule.sentence_after],
  );
  return (
    <div className="flex min-w-0 flex-col gap-1 rounded-md border bg-background p-2">
      <p className="text-xs text-muted-foreground">
        {label && <span className="font-medium text-foreground">{label}</span>}
        {label && " · "}
        {rule.name}
      </p>
      {rule.change === "moved" ? (
        <p className="text-xs text-muted-foreground">Only its place in the rule order changes; the rule itself stays as it is.</p>
      ) : diff ? (
        <>
          <p className="break-words">
            <span className="text-xs text-muted-foreground">Before: </span>
            <Marked parts={diff.before} tone="before" />
          </p>
          <p className="break-words">
            <span className="text-xs text-muted-foreground">After: </span>
            <Marked parts={diff.after} tone="after" />
          </p>
        </>
      ) : (
        <p className={cn("break-words", rule.change === "removed" && "text-muted-foreground line-through")}>
          {rule.sentence_after ?? rule.sentence_before}
        </p>
      )}
      {details && (rule.diff?.length ?? 0) > 0 && <RuleDiff rows={rule.diff!} />}
      {details && (rule.diff?.length ?? 0) === 0 && (rule.text_after ?? rule.text_before) && (
        <pre className="max-h-60 overflow-auto rounded-md border bg-muted/40 p-2 font-mono text-xs">{rule.text_after ?? rule.text_before}</pre>
      )}
    </div>
  );
}

function ruleStateWords(state: string): string {
  switch (state) {
    case "accepted":
      return "Accepted";
    case "declined":
      return "Declined";
    case "replaced":
      return "Replaced by a newer proposal";
    case "stale":
      return "Not applied: your rules changed meanwhile";
    case "expired":
      return "Not answered in time. Nothing was changed.";
    default:
      return "";
  }
}

function RuleProposal({ item }: { item: RuleProposalItem }) {
  const { chatId } = useChatContext();
  const { answer, pending } = useItemAnswer(chatId, item.id);
  const [details, setDetails] = useState(false);
  const open = item.state === "open";
  const test = item.test;
  return (
    <CardFrame
      open={open}
      danger={hasDanger(item.warnings)}
      icon={<Filter className="h-3.5 w-3.5" />}
      kicker={open ? "Rules · waiting for you" : ruleStateWords(item.state)}
      testId="assistant-rule-proposal"
    >
      <p className={cn("font-medium", item.state === "replaced" && "text-muted-foreground line-through")}>{item.title}</p>
      {item.state !== "replaced" && (
        <>
          {item.rules.map((rule) => (
            <ProposalRule key={`${rule.change}:${rule.stage_id}`} rule={rule} details={details} />
          ))}
          {(item.accounts?.length ?? 0) > 0 && (
            <div className="flex flex-wrap items-center gap-1 text-xs text-muted-foreground">
              Applies to <ChipRow chips={item.accounts!} />
            </div>
          )}
          {test && (
            <div className="flex flex-col gap-1">
              <p>
                Would have caught{" "}
                <span className="font-medium">
                  {test.matched_after} of your last {test.sample_size} mails
                </span>
                <span className="text-muted-foreground">
                  ; before this change, {test.matched_before === 0 ? "none" : test.matched_before}
                </span>
              </p>
              {(test.examples?.length ?? 0) > 0 && <ChipRow chips={test.examples!} />}
              {test.catches_origin === true && (
                <p className="flex items-center gap-1 text-green-700 dark:text-green-400">
                  <Check className="h-4 w-4" />
                  Catches the mail you started from
                </p>
              )}
            </div>
          )}
          <Warnings warnings={item.warnings} />
          <div className="flex flex-wrap items-center gap-2">
            {open && <ActionButtons actions={item.actions} pending={pending} onPress={(decision) => void answer({ decision })} />}
            <Button size="sm" variant="ghost" aria-expanded={details} onClick={() => setDetails((v) => !v)}>
              {details ? "Hide details" : "Show details"}
            </Button>
          </div>
        </>
      )}
      <AnsweredLine answer={item.answer} />
      <TechnicalDetails itemId={item.id} />
    </CardFrame>
  );
}

function SecretRequest({ item }: { item: SecretRequestItem }) {
  const { chatId } = useChatContext();
  const { answer, pending } = useItemAnswer(chatId, item.id);
  const open = item.state === "open";
  const help = safeWebUrl(item.help_url);
  return (
    <CardFrame
      open={open}
      icon={<KeyRound className="h-3.5 w-3.5" />}
      kicker={open ? "Waiting for you" : item.state === "filled" ? `Saved as ${item.secret_name}` : "Cancelled"}
      testId="assistant-secret-request"
    >
      <p>{item.prompt}</p>
      {help && (
        <a href={help} target="_blank" rel="noopener noreferrer" className="text-xs text-primary underline" title={help}>
          {item.help_label ?? "How to get one"} ({new URL(help).host})
        </a>
      )}
      {open && chatId && (
        <>
          <SaveKeyField
            label={item.field_label}
            save={async (value) => {
              await api.assistant.setSecret(chatId, item.secret_name, value);
            }}
          />
          <ActionButtons actions={item.actions} pending={pending} onPress={(decision) => void answer({ decision })} />
        </>
      )}
    </CardFrame>
  );
}

function ConnectionStatusIcon({ status }: { status: string }) {
  switch (status) {
    case "ok":
      return <Check aria-label="Works" className="mt-0.5 h-4 w-4 shrink-0 text-green-600" />;
    case "failed":
      return <X aria-label="Failed" className="mt-0.5 h-4 w-4 shrink-0 text-red-600" />;
    case "pending":
      return <Loader2 aria-label="Testing" className="mt-0.5 h-4 w-4 shrink-0 animate-spin text-muted-foreground" />;
    case "unchecked":
      return <Minus aria-label="Not tested" className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground" />;
    default:
      return <CircleDashed aria-hidden className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground" />;
  }
}

function ConnectionTest({ item }: { item: ConnectionTestItem }) {
  const router = useRouter();
  const total = item.folders_total ?? 0;
  const synced = Math.min(item.folders_synced ?? 0, total);
  return (
    <section data-testid="assistant-connection-test" className="flex flex-col gap-2 rounded-lg border p-3 text-sm">
      <div className="flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
        <Plug className="h-3.5 w-3.5" />
        {item.title}
      </div>
      <ul className="flex flex-col gap-2">
        {item.rows.map((row) => (
          <li key={row.id} className="flex items-start gap-2">
            <ConnectionStatusIcon status={row.status} />
            <div className="flex min-w-0 flex-col">
              <span>
                <span className="font-medium">{row.label}</span>
                {row.host && <span className="ml-1 text-muted-foreground">{row.host}</span>}
              </span>
              <span
                className={cn(
                  "text-xs",
                  row.status === "ok" && "text-green-700 dark:text-green-400",
                  row.status === "failed" && "text-red-700 dark:text-red-300",
                  row.status !== "ok" && row.status !== "failed" && "text-muted-foreground",
                )}
              >
                {row.text}
              </span>
            </div>
          </li>
        ))}
      </ul>
      {total > 0 && (
        <div className="flex flex-col gap-1">
          <span className="text-xs text-muted-foreground">
            Loading mail: {synced} of {total} folders done
          </span>
          <div className="h-1.5 overflow-hidden rounded-full bg-muted" role="progressbar" aria-valuemin={0} aria-valuemax={total} aria-valuenow={synced}>
            <div className="h-full bg-primary transition-[width]" style={{ width: `${(synced / total) * 100}%` }} />
          </div>
        </div>
      )}
      {item.state === "passed" && item.account && (
        <div className="flex flex-wrap items-center gap-2">
          <AssistantChip chip={item.account} />
          {!item.account.dav && !item.account.missing && (
            <Button size="sm" onClick={() => router.push(`/?account=${encodeURIComponent(item.account!.id)}`)}>
              Open inbox
            </Button>
          )}
        </div>
      )}
    </section>
  );
}

function SummaryDivider({ item }: { item: SummaryDividerItem }) {
  const [open, setOpen] = useState(false);
  const summary = useMemo(
    () =>
      open
        ? renderMarkdown(withoutIds(item.summary), {
            chip: () => null,
            link: (href, children, key) => (
              <TextLink key={key} href={href}>
                {children}
              </TextLink>
            ),
          })
        : null,
    [open, item.summary],
  );
  return (
    <div className="flex flex-col gap-1 py-1 text-xs text-muted-foreground">
      <div className="flex items-center gap-2">
        <span className="h-px flex-1 bg-border" />
        <span className="text-center">{item.text}</span>
        <button type="button" className="shrink-0 text-primary hover:underline" aria-expanded={open} onClick={() => setOpen((v) => !v)}>
          {open ? "Hide summary" : "Show summary"}
        </button>
        <span className="h-px flex-1 bg-border" />
      </div>
      {item.note && <p className="text-center">{item.note}</p>}
      {open && (
        <div className="flex flex-col gap-2 break-words rounded-md border bg-muted/30 p-2 text-sm leading-relaxed text-foreground [&_li]:my-0.5">
          {summary}
        </div>
      )}
    </div>
  );
}

function Notice({ item }: { item: NoticeItem }) {
  const { chatId } = useChatContext();
  const { answer, pending } = useItemAnswer(chatId, item.id);
  const waiting = (item.actions?.length ?? 0) > 0 && !item.answer;
  return (
    <div
      role={item.level === "error" ? "alert" : "status"}
      className={cn(
        "flex flex-col gap-2 rounded-md px-3 py-2 text-sm",
        item.level === "error" && "border border-red-600/50 bg-red-600/10 text-red-900 dark:text-red-200",
        item.level === "warning" && "border border-amber-500/50 bg-amber-500/10 text-amber-900 dark:text-amber-200",
        item.level !== "error" && item.level !== "warning" && "bg-muted/50 text-muted-foreground",
      )}
    >
      <p className="flex items-start gap-2">
        <Bell className="mt-0.5 h-3.5 w-3.5 shrink-0" />
        <span className="whitespace-pre-wrap break-words">{item.text}</span>
      </p>
      {waiting && <ActionButtons actions={item.actions} pending={pending} onPress={(decision) => void answer({ decision })} />}
      <AnsweredLine answer={item.answer} />
    </div>
  );
}

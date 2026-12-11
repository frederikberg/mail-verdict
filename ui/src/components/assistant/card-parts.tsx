"use client";

/** Pieces every waiting card shares: its warnings, its buttons, the line
 * saying how it was answered, and the technical details under it. */

import { useState, type ReactNode } from "react";
import { AlertTriangle, ChevronRight, Loader2, OctagonAlert } from "lucide-react";

import { Button } from "@/components/ui/button";
import { useChatContext } from "@/components/assistant/chat-context";
import { useItemDetails } from "@/hooks/use-assistant";
import { answerLine } from "@/lib/assistant/items";
import { cn } from "@/lib/utils";
import type { ItemAction, ItemAnswer, ItemWarning } from "@/types/assistant";

export function formatTime(iso: string): string {
  const date = new Date(iso);
  const sameDay = date.toDateString() === new Date().toDateString();
  return sameDay
    ? date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })
    : date.toLocaleString([], { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
}

/** Danger first. A danger warning is a red block with its own icon and
 * announced as an alert, so it cannot be read past; a caution is amber.
 * A level this client does not know is drawn as a caution. */
export function Warnings({ warnings }: { warnings: readonly ItemWarning[] | undefined }) {
  if (!warnings || warnings.length === 0) return null;
  const sorted = [...warnings].sort((a, b) => Number(b.level === "danger") - Number(a.level === "danger"));
  return (
    <div className="flex flex-col gap-1.5">
      {sorted.map((w, i) =>
        w.level === "danger" ? (
          <div
            key={i}
            role="alert"
            data-testid="assistant-warning-danger"
            className="flex items-start gap-2 rounded-md border-2 border-red-600 bg-red-600/10 px-2.5 py-2 text-sm font-semibold text-red-800 dark:border-red-500 dark:text-red-200"
          >
            <OctagonAlert aria-hidden className="mt-0.5 h-4 w-4 shrink-0" />
            <span>{w.text}</span>
          </div>
        ) : (
          <div
            key={i}
            role="note"
            data-testid="assistant-warning-caution"
            className="flex items-start gap-2 rounded-md border border-amber-500/50 bg-amber-500/10 px-2.5 py-1.5 text-sm text-amber-900 dark:text-amber-200"
          >
            <AlertTriangle aria-hidden className="mt-0.5 h-4 w-4 shrink-0" />
            <span>{w.text}</span>
          </div>
        ),
      )}
    </div>
  );
}

export function hasDanger(warnings: readonly ItemWarning[] | undefined): boolean {
  return !!warnings?.some((w) => w.level === "danger");
}

const STYLE_VARIANT = {
  primary: "default",
  secondary: "outline",
  destructive: "destructive",
} as const;

/** The item's buttons as the server listed them. `disabledIds` holds
 * actions that cannot be pressed in the card's current local state (no
 * row ticked); `onPress` receives the action's id. */
export function ActionButtons({
  actions,
  pending,
  onPress,
  disabledIds,
}: {
  actions: readonly ItemAction[] | undefined;
  pending: string | null;
  onPress: (id: string) => void;
  disabledIds?: ReadonlySet<string>;
}) {
  if (!actions || actions.length === 0) return null;
  return (
    <div className="flex flex-wrap gap-2">
      {actions.map((action) => (
        <Button
          key={action.id}
          size="sm"
          variant={STYLE_VARIANT[action.style as keyof typeof STYLE_VARIANT] ?? "outline"}
          disabled={pending !== null || disabledIds?.has(action.id)}
          onClick={() => onPress(action.id)}
        >
          {pending === action.id && <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" />}
          {action.label}
        </Button>
      ))}
    </div>
  );
}

export function AnsweredLine({ answer, fallback }: { answer: ItemAnswer | null | undefined; fallback?: string }) {
  if (!answer) return fallback ? <p className="text-xs text-muted-foreground">{fallback}</p> : null;
  return <p className="text-xs text-muted-foreground">{answerLine(answer, formatTime)}</p>;
}

/** The frame of a card that waits for the person: amber while open,
 * red-edged when it carries a danger warning, quiet once answered. */
export function CardFrame({
  open,
  danger,
  kicker,
  icon,
  children,
  testId,
}: {
  open: boolean;
  danger?: boolean;
  kicker: string;
  icon: ReactNode;
  children: ReactNode;
  testId?: string;
}) {
  return (
    <section
      data-testid={testId}
      className={cn(
        "flex min-w-0 flex-col gap-2 rounded-lg border p-3 text-sm",
        open && !danger && "border-amber-500/60 bg-amber-500/5",
        open && danger && "border-red-600/70 bg-red-600/5",
        !open && "bg-muted/20",
      )}
    >
      <div className="flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
        {icon}
        <span>{kicker}</span>
      </div>
      {children}
    </section>
  );
}

/** What "Show technical details" adds under an item: the model, its
 * tokens and the calls behind it, read when unfolded. */
export function TechnicalDetails({ itemId }: { itemId: string }) {
  const { chatId, technical } = useChatContext();
  const [open, setOpen] = useState(false);
  const { data, isLoading, error } = useItemDetails(chatId ?? "", itemId, technical && open && !!chatId);
  if (!technical || !chatId) return null;
  return (
    <div className="text-xs text-muted-foreground">
      <button
        type="button"
        className="inline-flex items-center gap-1 hover:text-foreground"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
      >
        <ChevronRight className={cn("h-3 w-3 transition-transform", open && "rotate-90")} />
        Technical details
      </button>
      {open && (
        <div className="mt-1 flex flex-col gap-1.5 rounded-md border bg-muted/30 p-2 font-mono">
          {isLoading && <span>Loading…</span>}
          {error && <span className="text-destructive">Could not load: {error.message}</span>}
          {data && (
            <>
              <span>
                {data.model ?? "no model call"}
                {data.input_tokens != null && ` · ${data.input_tokens} in`}
                {data.output_tokens != null && ` · ${data.output_tokens} out`}
              </span>
              {(data.calls ?? []).map((call, i) => (
                <details key={i} className="min-w-0">
                  <summary className={cn("cursor-pointer", call.is_error && "text-destructive")}>
                    {call.tool}
                    {call.duration_ms != null && ` · ${call.duration_ms} ms`}
                  </summary>
                  <pre className="mt-1 max-h-60 overflow-auto whitespace-pre-wrap break-all">
                    {JSON.stringify(call.arguments, null, 2)}
                  </pre>
                  <pre className="mt-1 max-h-60 overflow-auto whitespace-pre-wrap break-all">{call.result}</pre>
                </details>
              ))}
            </>
          )}
        </div>
      )}
    </div>
  );
}

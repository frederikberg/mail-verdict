/**
 * The Assistant page's address: `/assistant?chat=<id>` for a chat, or
 * `/assistant?new=<starter>` for one not sent yet -- it becomes a chat with
 * its first message, so opening one and leaving leaves nothing behind.
 * Query parameters, not path segments: the static export has no page for a
 * path it never generated.
 */

import type { MailIntent } from "@/types/assistant";
import type { DraftStarter } from "@/lib/assistant/starters";

export type AssistantView = { kind: "chat"; chatId: string } | { kind: "draft"; draft: DraftStarter } | { kind: "none" };

const INTENTS: readonly MailIntent[] = ["ask", "summarise", "draft_reply", "add_to_calendar", "add_to_contacts"];

export function assistantHref(view: AssistantView): string {
  if (view.kind === "chat") return `/assistant?chat=${encodeURIComponent(view.chatId)}`;
  if (view.kind === "none") return "/assistant";
  const params = new URLSearchParams({ new: view.draft.kind });
  if (view.draft.kind !== "blank" && view.draft.messageId) params.set("message", view.draft.messageId);
  if (view.draft.kind === "mail") params.set("intent", view.draft.intent);
  return `/assistant?${params.toString()}`;
}

export function parseAssistantView(params: URLSearchParams): AssistantView {
  const chatId = params.get("chat");
  if (chatId) return { kind: "chat", chatId };
  const starter = params.get("new");
  const messageId = params.get("message");
  if (starter === "blank") return { kind: "draft", draft: { kind: "blank" } };
  if (starter === "rule") return { kind: "draft", draft: { kind: "rule", messageId } };
  if (starter === "mail" && messageId) {
    const raw = params.get("intent");
    const intent = INTENTS.find((i) => i === raw) ?? "ask";
    return { kind: "draft", draft: { kind: "mail", messageId, intent } };
  }
  return { kind: "none" };
}

/** A key that changes exactly when the view is a different chat or draft:
 * the transcript and composer are remounted on it, so a new chat starts
 * at its end and with its own text. */
export function viewKey(view: AssistantView): string {
  if (view.kind === "chat") return `chat:${view.chatId}`;
  if (view.kind === "none") return "none";
  return `draft:${assistantHref(view)}`;
}

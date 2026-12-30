"use client";

/**
 * One open chat, or a draft that becomes one with its first message: the
 * header, the transcript and the message field.
 */

import { useCallback, useEffect, useMemo, useRef } from "react";
import { useQueryClient } from "@tanstack/react-query";

import { ChatContextProvider } from "@/components/assistant/chat-context";
import { ChatHeader } from "@/components/assistant/chat-header";
import { Composer, type ComposerHandle } from "@/components/assistant/composer";
import { SecretsButton } from "@/components/assistant/secrets";
import { Transcript } from "@/components/assistant/transcript";
import { useAssistantState, useChat, useTranscript, writeChatRow, writeItem } from "@/hooks/use-assistant";
import { useAssistantUserSettings } from "@/hooks/use-assistant-settings";
import { useChatActions } from "@/hooks/use-chat-actions";
import { useToast } from "@/hooks/use-toast";
import { api, ApiError } from "@/lib/api";
import { assistantKeys } from "@/lib/assistant/cache";
import { chipAction, type PreviewTarget } from "@/lib/assistant/chips";
import { messageDeclinesWaiting, workingLine } from "@/lib/assistant/items";
import { deviceTimezone, draftChatRequest, newClientId, type DraftStarter } from "@/lib/assistant/starters";
import { UnavailableWords } from "@/components/assistant/unavailable-words";
import { sendRefusalWords } from "@/lib/assistant/words";
import type { AssistantView } from "@/lib/assistant/url";
import type { ChatCreateRequest, ChatDetail, MailIntent } from "@/types/assistant";

const STARTER_LINES = [
  "What needs my answer?",
  "Find a mail",
  "What is on this week?",
  "Add an event",
  "Tidy my inbox",
];

/** What a chat opened from a mail can start as in one click: the mail's
 * intent, and the first message the person sends with it. */
const MAIL_ACTIONS: { label: string; intent: MailIntent; text: string }[] = [
  { label: "Add to Calendar", intent: "add_to_calendar", text: "Add this to my calendar." },
  { label: "Add to Contacts", intent: "add_to_contacts", text: "Add the sender to my contacts." },
];

const SETUP_KINDS = new Set(["setup_mail", "setup_dav", "fix_account"]);

function draftTitle(draft: DraftStarter): string {
  if (draft.kind === "rule") return draft.messageId ? "Rule from a mail" : "New rule";
  if (draft.kind === "mail") return "About a mail";
  return "New chat";
}

function draftPlaceholder(draft: DraftStarter): string {
  if (draft.kind === "rule") {
    return draft.messageId ? "These should go to Newsletter too" : "Everything from my landlord goes to Housing";
  }
  if (draft.kind === "mail") return "Ask about this mail";
  return "Ask anything about your mail, calendar or contacts";
}

/** What a chat opened from a mail or the Rules page is for, until its
 * first message. */
function draftIntro(draft: DraftStarter): string {
  if (draft.kind === "rule") {
    return "Say in your own words which mail the rule is for and what should happen to it. The assistant writes the rule and tests it on your recent mail; nothing changes until you accept it.";
  }
  return "Ask anything about this mail, or have a reply drafted or an event added from it.";
}

function refusalOf(err: unknown, resetsAt: { resets_at: string } | null): string {
  if (err instanceof ApiError) return sendRefusalWords(err.status, err.message, resetsAt);
  return sendRefusalWords(0, "", resetsAt);
}

/** Opens a chat whose first message has files: they belong to a chat, so it
 * comes first, then they, then the message. A chat that got no message is
 * taken away again; what was typed and chosen is still in the field. */
async function createWithFiles(request: ChatCreateRequest, files: File[]): Promise<ChatDetail> {
  const { id } = await api.assistant.createChat({ starter: request.starter, timezone: request.timezone });
  try {
    const uploaded: string[] = [];
    for (const file of files) {
      const info = await api.assistant.upload(id, file);
      if (info.id) uploaded.push(info.id);
    }
    await api.assistant.send(id, {
      text: request.text ?? "", attachment_ids: uploaded, timezone: request.timezone,
      client_id: request.client_id,
    });
  } catch (err) {
    await api.assistant.deleteChat(id).catch(() => undefined);
    throw err;
  }
  return api.assistant.chat(id);
}

export function ChatView({
  view,
  isMobile,
  show,
  openPreview,
}: {
  view: Exclude<AssistantView, { kind: "none" }>;
  /** The narrow layout: a back button in the header, nothing opened beside the chat. */
  isMobile: boolean;
  /** Where the chat shows another view (back to the list, a draft that became a chat). */
  show: (view: AssistantView, mode?: "push" | "replace") => void;
  openPreview: (target: PreviewTarget | null) => void;
}) {
  const qc = useQueryClient();
  const { push } = useToast();
  const chatId = view.kind === "chat" ? view.chatId : null;
  const draft = view.kind === "draft" ? view.draft : null;
  const { data: chat, error: chatError } = useChat(chatId);
  const { window, loadOlder, isLoading } = useTranscript(chatId);
  const { data: state } = useAssistantState();
  const { technical } = useAssistantUserSettings();
  const { rename, remove } = useChatActions();
  const composerRef = useRef<ComposerHandle>(null);
  const clientIdRef = useRef<string | null>(null);
  const startingRef = useRef(false);

  // What the chat was opened on shows beside it from the start.
  const originShownRef = useRef(false);
  useEffect(() => {
    if (originShownRef.current) return;
    if (draft && draft.kind !== "blank" && draft.messageId) {
      originShownRef.current = true;
      if (!isMobile) openPreview({ kind: "mail", id: draft.messageId, accountId: null, folderId: null });
    } else if (chat?.origin) {
      originShownRef.current = true;
      const action = chipAction(chat.origin);
      if (action.type === "preview" && !isMobile) openPreview(action.target);
    }
  }, [draft, chat?.origin, openPreview, isMobile]);

  // A chat opened from a mail or the Rules page is there to be written in.
  // Mounted once per chat (the page keys it), so this runs once.
  useEffect(() => {
    if (view.kind === "draft") composerRef.current?.focus();
  }, []);

  /** `intent` starts a chat opened from a mail as something other than a
   * question about it (one of MAIL_ACTIONS). */
  const send = useCallback(
    async (
      text: string, attachmentIds: string[], files: File[] = [], intent?: MailIntent,
    ): Promise<string | null> => {
      clientIdRef.current ??= newClientId();
      try {
        if (draft) {
          const starter = intent && draft.kind === "mail" ? { ...draft, intent } : draft;
          const request = draftChatRequest(starter, text, clientIdRef.current);
          const created = files.length > 0
            ? await createWithFiles(request, files)
            : await api.assistant.createChat(request);
          clientIdRef.current = null;
          qc.setQueryData<ChatDetail>(assistantKeys.chat(created.id), created);
          qc.invalidateQueries({ queryKey: assistantKeys.chatLists });
          show({ kind: "chat", chatId: created.id }, "replace");
          return null;
        }
        const accepted = await api.assistant.send(chatId!, {
          text,
          attachment_ids: attachmentIds,
          timezone: deviceTimezone(),
          client_id: clientIdRef.current,
        });
        clientIdRef.current = null;
        writeChatRow(qc, accepted.chat);
        writeItem(qc, chatId!, accepted.item);
        return null;
      } catch (err) {
        // A refused message was not stored: the next try is a new attempt.
        if (err instanceof ApiError) clientIdRef.current = null;
        return refusalOf(err, state?.allowance ?? null);
      }
    },
    [draft, chatId, qc, state?.allowance, show],
  );

  const stop = useCallback(() => {
    if (!chatId) return;
    api.assistant
      .stop(chatId)
      .then((row) => writeChatRow(qc, row))
      .catch((err: Error) => push(`Could not stop: ${err.message}`, "error"));
  }, [chatId, qc, push]);

  const compact = useCallback(() => {
    if (!chatId) return;
    api.assistant
      .compact(chatId)
      .then((row) => writeChatRow(qc, row))
      .catch((err: Error) => push(`Could not summarise: ${err.message}`, "error"));
  }, [chatId, qc, push]);

  const context = useMemo(
    () => ({
      chatId,
      openPreview: (target: PreviewTarget) => openPreview(target),
      secrets: chat?.secrets ?? [],
      technical,
    }),
    [chatId, openPreview, chat?.secrets, technical],
  );

  if (chatError) {
    const gone = chatError instanceof ApiError && chatError.status === 404;
    return (
      <div className="flex flex-1 items-center justify-center p-6 text-sm text-muted-foreground">
        {gone ? "This chat does not exist any more." : `Could not open the chat: ${chatError.message}`}
      </div>
    );
  }

  const items = window?.items ?? [];
  const isSetup = !!chat && SETUP_KINDS.has(chat.starter_kind);
  const running = chat?.status === "running";
  const title = chat?.title ?? (draft ? draftTitle(draft) : "");
  const unavailable = state && !state.available;
  const placeholder = messageDeclinesWaiting(items)
    ? "Sending this declines the waiting change"
    : draft
      ? draftPlaceholder(draft)
      : "Message";

  return (
    <ChatContextProvider value={context}>
      <div className="flex min-h-0 min-w-0 flex-1 flex-col">
        <ChatHeader
          title={title}
          chat={chat ?? null}
          isMobile={isMobile}
          onBack={() => show({ kind: "none" })}
          onRename={(next) => (chatId ? rename(chatId, next) : Promise.resolve(false))}
          onCompact={compact}
          onDelete={() => {
            if (!chatId) return;
            show({ kind: "none" }, "replace");
            remove(chatId, false);
          }}
        />
        <Transcript
          key={chatId ?? "draft"}
          window={window}
          loadOlder={() => void loadOlder()}
          working={workingLine(items, running)}
          empty={
            draft?.kind === "blank" ? (
              <div className="mx-auto flex max-w-md flex-col items-center gap-2 py-10">
                <p className="text-sm text-muted-foreground">Ask about your mail, calendar and contacts, or start with one of these:</p>
                <div className="flex flex-wrap justify-center gap-2">
                  {STARTER_LINES.map((line) => (
                    <button
                      key={line}
                      type="button"
                      className="rounded-full border px-3 py-1 text-sm hover:bg-accent"
                      onClick={() => composerRef.current?.offer(line)}
                    >
                      {line}
                    </button>
                  ))}
                </div>
              </div>
            ) : draft?.kind === "mail" && draft.intent === "ask" ? (
              <div className="mx-auto flex max-w-md flex-col items-center gap-2 py-10">
                <p className="text-center text-sm text-muted-foreground">{draftIntro(draft)}</p>
                <div className="flex flex-wrap justify-center gap-2">
                  {MAIL_ACTIONS.map((action) => (
                    <button
                      key={action.intent}
                      type="button"
                      className="rounded-full border px-3 py-1 text-sm hover:bg-accent"
                      onClick={() => {
                        // One start per draft: a second click before the chat
                        // exists would ask for a second one.
                        if (startingRef.current) return;
                        startingRef.current = true;
                        void send(action.text, [], [], action.intent).then((refusal) => {
                          startingRef.current = false;
                          if (refusal) push(refusal, "error");
                        });
                      }}
                    >
                      {action.label}
                    </button>
                  ))}
                </div>
              </div>
            ) : draft ? (
              <p className="mx-auto max-w-md py-10 text-center text-sm text-muted-foreground">{draftIntro(draft)}</p>
            ) : chatId && isLoading ? (
              <p className="py-10 text-center text-sm text-muted-foreground">Loading…</p>
            ) : null
          }
        />
        {unavailable && (
          <p role="status" className="mx-4 mb-1 rounded-md bg-muted px-3 py-2 text-xs text-muted-foreground">
            <UnavailableWords reason={state.unavailable_reason} />
          </p>
        )}
        <Composer
          ref={composerRef}
          key={chatId ?? `draft:${JSON.stringify(draft)}`}
          draftKey={chatId ?? `draft:${JSON.stringify(draft)}`}
          chatId={chatId}
          placeholder={placeholder}
          onSend={send}
          running={running}
          onStop={stop}
          disabled={!!unavailable}
          hint={isSetup ? "Passwords go in the key field, never in the message." : undefined}
          tools={isSetup && chatId ? <SecretsButton chatId={chatId} secrets={chat?.secrets ?? []} /> : undefined}
          limits={state ? { maxBytes: state.max_attachment_bytes, types: state.attachment_content_types } : null}
        />
      </div>
    </ChatContextProvider>
  );
}

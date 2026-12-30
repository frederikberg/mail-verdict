"use client";

/**
 * The Assistant page. On a computer: the open chat and, beside it, what a
 * chip points at; the chat list sits in the sidebar. On a phone: the chat
 * list, or one chat, with a chip opening in a sheet from the bottom.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "next/navigation";
import { Plus, Sparkles } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Sheet, SheetContent, SheetTitle } from "@/components/ui/sheet";
import { ChatList } from "@/components/assistant/chat-list";
import { ChatView } from "@/components/assistant/chat-view";
import { PreviewPane } from "@/components/assistant/preview";
import { ProviderNotice } from "@/components/assistant/provider-notice";
import { useIsMobile } from "@/hooks/use-mobile";
import { previewKey, type PreviewTarget } from "@/lib/assistant/chips";
import { showAssistantView } from "@/lib/assistant/navigation";
import { api } from "@/lib/api";
import { userLocalStorage } from "@/lib/user-storage";
import { parseAssistantView, viewKey } from "@/lib/assistant/url";
import { useShortcutBindings } from "@/lib/shortcut-bindings";
import { matchAction } from "@/lib/shortcuts";
import { isEditableElement } from "@/lib/utils";

/** "n" (rebindable) opens a new chat from anywhere on the page but a text
 * field or a dialog. */
function useNewChatShortcut() {
  const bindings = useShortcutBindings();
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (isEditableElement(e.target)) return;
      if (e.target instanceof Element && e.target.closest('[role="dialog"], [role="alertdialog"], [role="menu"]')) return;
      if (matchAction(e, bindings, "assistant") !== "assistant_new_chat") return;
      e.preventDefault();
      showAssistantView({ kind: "draft", draft: { kind: "blank" } });
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [bindings]);
}

/** The chat last on screen, per person. */
const LAST_CHAT_KEY = "mailverdict:last-chat";

export function AssistantPage() {
  const params = useSearchParams();
  const search = params.toString();
  // One object per address, so a re-render hands the chat the same view.
  const view = useMemo(() => parseAssistantView(new URLSearchParams(search)), [search]);
  const key = viewKey(view);
  const isMobile = useIsMobile() === true;
  const [preview, setPreview] = useState<PreviewTarget | null>(null);
  useNewChatShortcut();

  // Coming to the page without naming a chat opens the one last looked at,
  // if it still exists. Only on arriving: going back to the list from a chat
  // stays on the list.
  const arrivedWithoutRef = useRef(view.kind === "none");
  useEffect(() => {
    if (!arrivedWithoutRef.current) return;
    arrivedWithoutRef.current = false;
    const last = userLocalStorage().getItem(LAST_CHAT_KEY);
    if (!last) return;
    api.assistant.chat(last).then(
      () => {
        if (window.location.pathname === "/assistant" && !window.location.search) {
          showAssistantView({ kind: "chat", chatId: last }, "replace");
        }
      },
      () => userLocalStorage().removeItem(LAST_CHAT_KEY),
    );
  }, []);
  useEffect(() => {
    if (view.kind === "chat") userLocalStorage().setItem(LAST_CHAT_KEY, view.chatId);
  }, [view]);

  // A different chat starts without the last one's preview. Reset during
  // render, so the new chat's own origin (set from its effect) survives.
  const [previewFor, setPreviewFor] = useState(key);
  if (previewFor !== key) {
    setPreviewFor(key);
    setPreview(null);
  }

  const openPreview = useCallback((target: PreviewTarget | null) => {
    setPreview((current) => (current && target && previewKey(current) === previewKey(target) ? current : target));
  }, []);

  const newChat = () => showAssistantView({ kind: "draft", draft: { kind: "blank" } });
  const openChat = (chatId: string) => showAssistantView({ kind: "chat", chatId });

  if (isMobile && view.kind === "none") {
    return (
      <div className="flex h-full min-h-0 flex-col">
        <ProviderNotice />
        <div className="min-h-0 flex-1 overflow-y-auto p-3">
          <ChatList activeChatId={null} onOpen={openChat} onNew={newChat} />
        </div>
      </div>
    );
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      <ProviderNotice />
      <div className="flex min-h-0 flex-1">
        {view.kind === "none" ? (
          <div className="flex flex-1 flex-col items-center justify-center gap-3 p-6 text-center text-sm text-muted-foreground">
            <Sparkles className="h-10 w-10 opacity-40" />
            <p>Open a chat from the list on the left, or start a new one.</p>
            <Button onClick={newChat}>
              <Plus className="mr-1 h-4 w-4" />
              New chat
            </Button>
          </div>
        ) : (
          <ChatView key={key} view={view} isMobile={isMobile} show={showAssistantView} openPreview={openPreview} />
        )}
        {!isMobile && preview && (
          <aside className="flex w-[min(440px,40%)] min-w-0 shrink-0 flex-col border-l" aria-label="Preview">
            <PreviewPane key={previewKey(preview)} target={preview} onClose={() => setPreview(null)} />
          </aside>
        )}
      </div>
      {isMobile && (
        <Sheet open={!!preview} onOpenChange={(open) => !open && setPreview(null)}>
          <SheetContent side="bottom" showCloseButton={false} className="flex h-[85dvh] flex-col gap-0 p-0">
            <SheetTitle className="sr-only">Preview</SheetTitle>
            {preview && <PreviewPane key={previewKey(preview)} target={preview} onClose={() => setPreview(null)} />}
          </SheetContent>
        </Sheet>
      )}
    </div>
  );
}

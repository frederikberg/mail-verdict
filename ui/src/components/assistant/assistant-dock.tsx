"use client";

/**
 * The assistant docked on the right of the page on wide screens: the same
 * chat as the Assistant page, beside whatever the person is looking at.
 * Open or closed is remembered; the Assistant page (sidebar entry) stays.
 */

import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { useAtom, useAtomValue } from "jotai";
import { ExternalLink, Sparkles, X } from "lucide-react";

import { Button, buttonVariants } from "@/components/ui/button";
import { Sheet, SheetContent, SheetTitle } from "@/components/ui/sheet";
import { ChatList } from "@/components/assistant/chat-list";
import { ChatView } from "@/components/assistant/chat-view";
import { PreviewPane } from "@/components/assistant/preview";
import { ProviderNotice } from "@/components/assistant/provider-notice";
import { useIsWideScreen } from "@/hooks/use-mobile";
import { previewKey, type PreviewTarget } from "@/lib/assistant/chips";
import { assistantDockOpenAtom, assistantDockViewAtom, viewOnOpen } from "@/lib/assistant/dock";
import { assistantHref, viewKey } from "@/lib/assistant/url";
import { selectedMailIdAtom } from "@/lib/atoms";
import { setDockChat } from "@/lib/live-notifications";

/** The dock has nothing to do on the Assistant page, which is the same chat
 * at full size. */
function useDockAvailable(): boolean {
  const wide = useIsWideScreen();
  return wide && !usePathname().startsWith("/assistant");
}

export function AssistantDock() {
  const available = useDockAvailable();
  const [open, setOpen] = useAtom(assistantDockOpenAtom);
  const [view, setView] = useAtom(assistantDockViewAtom);
  const [preview, setPreview] = useState<PreviewTarget | null>(null);
  const openPreview = useCallback((target: PreviewTarget | null) => setPreview(target), []);
  const shownChatId = available && open && view.kind === "chat" ? view.chatId : null;
  useEffect(() => {
    setDockChat(shownChatId);
    return () => setDockChat(null);
  }, [shownChatId]);
  if (!available || !open) return null;

  return (
    <aside aria-label="Assistant" className="flex h-full w-[min(380px,36vw)] min-w-0 shrink-0 flex-col border-l bg-background">
      <div className="flex h-9 shrink-0 items-center gap-1 border-b px-2">
        <Sparkles aria-hidden className="h-3.5 w-3.5 text-muted-foreground" />
        <span className="min-w-0 flex-1 truncate text-xs font-medium">Assistant</span>
        <Link
          href={assistantHref(view)}
          prefetch={false}
          className={buttonVariants({ variant: "ghost", size: "icon", className: "h-7 w-7" })}
          title="Open as a page"
          aria-label="Open as a page"
        >
          <ExternalLink className="h-3.5 w-3.5" />
        </Link>
        <Button variant="ghost" size="icon" className="h-7 w-7" title="Close the assistant" aria-label="Close the assistant" onClick={() => setOpen(false)}>
          <X className="h-3.5 w-3.5" />
        </Button>
      </div>
      <ProviderNotice />
      {view.kind === "none" ? (
        <div className="min-h-0 flex-1 overflow-y-auto p-3">
          <ChatList
            activeChatId={null}
            onOpen={(chatId) => setView({ kind: "chat", chatId })}
            onNew={() => setView({ kind: "draft", draft: { kind: "blank" } })}
          />
        </div>
      ) : (
        // The narrow layout: back to the chat list in the header, the
        // "ask before changes" switch on a row of its own.
        <ChatView key={viewKey(view)} view={view} isMobile show={setView} openPreview={openPreview} />
      )}
      <Sheet open={!!preview} onOpenChange={(next) => !next && setPreview(null)}>
        <SheetContent side="bottom" showCloseButton={false} className="flex h-[85dvh] flex-col gap-0 p-0">
          <SheetTitle className="sr-only">Preview</SheetTitle>
          {preview && <PreviewPane key={previewKey(preview)} target={preview} onClose={() => setPreview(null)} />}
        </SheetContent>
      </Sheet>
    </aside>
  );
}

/** The header button that opens and closes the dock. Opened on the mail
 * page with nothing shown yet, the dock starts a question about the open
 * mail. */
export function AssistantDockToggle() {
  const available = useDockAvailable();
  const pathname = usePathname();
  const [open, setOpen] = useAtom(assistantDockOpenAtom);
  const [view, setView] = useAtom(assistantDockViewAtom);
  const openMailId = useAtomValue(selectedMailIdAtom);
  if (!available) return null;
  return (
    <Button
      variant={open ? "secondary" : "ghost"}
      size="icon"
      className="h-7 w-7"
      aria-pressed={open}
      title={open ? "Close the assistant" : "Open the assistant beside this page"}
      aria-label="Assistant"
      onClick={() => {
        if (!open) setView(viewOnOpen(view, pathname === "/" ? openMailId : null));
        setOpen(!open);
      }}
    >
      <Sparkles className="h-4 w-4" />
    </Button>
  );
}

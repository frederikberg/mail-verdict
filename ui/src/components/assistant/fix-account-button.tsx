"use client";

/** "Fix with the assistant" on an account in error: opens a setup chat
 * that knows which account it is and reads its error. */

import { useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { Loader2, Sparkles } from "lucide-react";

import { Button } from "@/components/ui/button";
import { useAssistantState } from "@/hooks/use-assistant";
import { useToast } from "@/hooks/use-toast";
import { api } from "@/lib/api";
import { fixAccountRequest, newClientId } from "@/lib/assistant/starters";
import { assistantHref } from "@/lib/assistant/url";

export function FixWithAssistantButton({ account }: { account: { kind: "mail" | "dav"; id: string; name: string } }) {
  const { data: state } = useAssistantState();
  const router = useRouter();
  const { push } = useToast();
  const [opening, setOpening] = useState(false);
  const busyRef = useRef(false);
  if (!state?.available || state.setup_unavailable) return null;
  return (
    <Button
      size="sm"
      variant="outline"
      className="self-start"
      disabled={opening}
      onClick={async () => {
        if (busyRef.current) return;
        busyRef.current = true;
        setOpening(true);
        try {
          const chat = await api.assistant.createChat(fixAccountRequest(account, newClientId()));
          router.push(assistantHref({ kind: "chat", chatId: chat.id }));
        } catch (err) {
          push(`Could not open a chat: ${err instanceof Error ? err.message : "unknown error"}`, "error");
        } finally {
          busyRef.current = false;
          setOpening(false);
        }
      }}
    >
      {opening ? <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" /> : <Sparkles className="mr-1 h-3.5 w-3.5" />}
      Fix with the assistant
    </Button>
  );
}

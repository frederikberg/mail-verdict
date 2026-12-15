"use client";

/**
 * Shown on the Assistant page until the person has read it for the provider
 * the server uses now: where their words and the mail the assistant reads
 * go. It shows again when the instance changes provider. Also says, for as long
 * as it holds, why the assistant cannot answer.
 */

import { useQueryClient } from "@tanstack/react-query";
import { Info } from "lucide-react";

import { Button } from "@/components/ui/button";
import { useAssistantState } from "@/hooks/use-assistant";
import { useAssistantUserSettings } from "@/hooks/use-assistant-settings";
import { assistantKeys } from "@/lib/assistant/cache";
import { unavailableWords } from "@/lib/assistant/words";

export function ProviderNotice() {
  const { data: state } = useAssistantState();
  const { set } = useAssistantUserSettings();
  const qc = useQueryClient();

  if (state && !state.available) {
    return (
      <div role="status" className="flex items-start gap-2 border-b bg-muted/40 px-4 py-2 text-sm text-muted-foreground">
        <Info className="mt-0.5 h-4 w-4 shrink-0" />
        <span>{unavailableWords(state.unavailable_reason)}</span>
      </div>
    );
  }
  if (!state?.provider || !state.provider_notice_pending) return null;
  const provider = state.provider;
  return (
    <div role="note" className="flex flex-wrap items-center gap-2 border-b bg-sky-500/10 px-4 py-2 text-sm">
      <Info className="h-4 w-4 shrink-0 text-sky-700 dark:text-sky-300" />
      <span className="min-w-0 flex-1">
        What you ask, and the mail the assistant reads to answer, is sent to {state.provider} to produce the
        answer.
      </span>
      <Button
        size="sm"
        variant="outline"
        onClick={() =>
          void set("provider_notice_acknowledged_provider", provider).then(() =>
            qc.invalidateQueries({ queryKey: assistantKeys.state }),
          )
        }
      >
        OK
      </Button>
    </div>
  );
}

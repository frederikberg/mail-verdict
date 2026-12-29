"use client";

/**
 * What keeps the assistant from answering, where its answer would be: the
 * question whether mail may go to its AI provider, a no to that question with
 * the way back, or whatever the server gives as the reason.
 */

import { Info } from "lucide-react";

import { Question } from "@/components/common/ai-provider-question";
import { Button } from "@/components/ui/button";
import { useAiProviders, useAnswerAiProviders } from "@/hooks/use-ai-providers";
import { useAssistantState } from "@/hooks/use-assistant";
import { providerLabel } from "@/lib/ai-provider-words";
import { unavailableWords } from "@/lib/assistant/words";

export function ProviderNotice() {
  const { data: state } = useAssistantState();
  const { data: providers } = useAiProviders();
  const answer = useAnswerAiProviders();

  if (state && !state.available) {
    return (
      <div role="status" className="flex items-start gap-2 border-b bg-muted/40 px-4 py-2 text-sm text-muted-foreground">
        <Info className="mt-0.5 h-4 w-4 shrink-0" />
        <span>{unavailableWords(state.unavailable_reason)}</span>
      </div>
    );
  }
  const open = providers?.filter((p) => p.agreed === null) ?? [];
  if (open.some((p) => p.purposes.includes("assistant"))) {
    return <Question providers={open} answer={answer} />;
  }
  const refused = providers?.filter((p) => p.agreed === false && p.purposes.includes("assistant")) ?? [];
  if (refused.length === 0) return null;
  return (
    <div role="status" className="flex flex-wrap items-center gap-2 border-b bg-muted/40 px-4 py-2 text-sm text-muted-foreground">
      <Info className="h-4 w-4 shrink-0" />
      <span className="min-w-0 flex-1 basis-60">
        The assistant is off, since your mail may not go to {providerLabel(refused[0])}.
      </span>
      <Button
        size="sm"
        variant="outline"
        disabled={answer.isPending}
        onClick={() => answer.mutate({ providers: refused, agreed: true })}
      >
        Allow it
      </Button>
    </div>
  );
}

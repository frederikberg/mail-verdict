"use client";

/**
 * The one question about AI providers, in one line above the mail, until it is
 * answered. The mail works meanwhile, and says so.
 */

import { usePathname } from "next/navigation";
import { Sparkles } from "lucide-react";

import { Button } from "@/components/ui/button";
import { useAiProviders, useAnswerAiProviders } from "@/hooks/use-ai-providers";
import { questionText } from "@/lib/ai-provider-words";

export function AiProviderQuestion() {
  const { data: providers } = useAiProviders();
  const answer = useAnswerAiProviders();
  const pathname = usePathname();
  const open = providers?.filter((p) => p.agreed === null) ?? [];

  // The assistant's own page asks where its answer would be.
  if (open.length === 0 || pathname.startsWith("/assistant")) return null;
  return <Question providers={open} answer={answer} />;
}

export function Question({
  providers,
  answer,
}: {
  providers: NonNullable<ReturnType<typeof useAiProviders>["data"]>;
  answer: ReturnType<typeof useAnswerAiProviders>;
}) {
  const say = (agreed: boolean) => answer.mutate({ providers, agreed });
  return (
    <section
      aria-label="AI provider"
      data-testid="ai-provider-question"
      className="flex flex-wrap items-center gap-x-3 gap-y-2 border-b bg-accent/50 px-3 py-2 text-sm"
    >
      <Sparkles className="h-4 w-4 shrink-0 text-muted-foreground" />
      <p className="min-w-0 flex-1 basis-60">
        {questionText(providers)}{" "}
        <span className="text-muted-foreground">Until you say yes, your mail works without it.</span>
      </p>
      <div className="flex gap-2">
        <Button size="sm" disabled={answer.isPending} onClick={() => say(true)}>
          Yes
        </Button>
        <Button size="sm" variant="ghost" disabled={answer.isPending} onClick={() => say(false)}>
          No
        </Button>
      </div>
    </section>
  );
}

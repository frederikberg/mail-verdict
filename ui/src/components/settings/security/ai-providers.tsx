"use client";

/** Where the person's mail goes for AI features, and the switch for each. */

import { CategoryHeader } from "@/components/settings/blocks";
import { Switch } from "@/components/ui/switch";
import { useAiProviders, useAnswerAiProviders } from "@/hooks/use-ai-providers";
import { providerLabel, purposesText } from "@/lib/ai-provider-words";

export function AiProviders() {
  const { data: providers } = useAiProviders();
  const answer = useAnswerAiProviders();
  // Nothing goes anywhere on a server without AI features.
  if (!providers || providers.length === 0) return null;
  return (
    <section className="flex flex-col gap-3">
      <CategoryHeader
        title="AI providers"
        description="Who may receive your mail for the features named here. Switched off, your mail works without them."
      />
      <ul className="divide-y rounded-lg border">
        {providers.map((provider) => (
          <li key={provider.address}>
            <label className="flex items-center gap-3 px-3 py-3 text-sm">
              <span className="min-w-0 flex-1">
                <span className="font-medium">{providerLabel(provider)}</span>
                {provider.name && (
                  <span className="text-muted-foreground"> ({provider.address})</span>
                )}
                <span className="block text-xs text-muted-foreground">
                  For {purposesText(provider.purposes)}
                  {provider.agreed === null && ". You have not answered yet."}
                </span>
              </span>
              <Switch
                aria-label={`My mail may go to ${providerLabel(provider)}`}
                checked={provider.agreed === true}
                disabled={answer.isPending}
                onCheckedChange={(agreed) => answer.mutate({ providers: [provider], agreed })}
              />
            </label>
          </li>
        ))}
      </ul>
    </section>
  );
}

/** TanStack Query hooks for the AI providers the person's mail may go to. */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { useToast } from "@/hooks/use-toast";
import { api } from "@/lib/api";
import { assistantKeys } from "@/lib/assistant/cache";
import type { AiProvider, AiPurpose, SettingsChanges } from "@/types/ai-providers";

export const aiProviderKeys = {
  all: ["ai-providers"] as const,
  mine: ["ai-providers", "mine"] as const,
  usage: ["ai-providers", "usage"] as const,
  preview: (changes: SettingsChanges) => ["ai-providers", "preview", changes] as const,
};

export function useAiProviders() {
  return useQuery({
    queryKey: aiProviderKeys.mine,
    queryFn: () => api.aiProviders.mine(),
    staleTime: 60_000,
  });
}

/** The addresses the person has not answered for yet. */
export function useOpenAiProviders(): AiProvider[] {
  const { data } = useAiProviders();
  return data?.filter((p) => p.agreed === null) ?? [];
}

/** The person's answer for the provider behind one feature: false once any
 * address it needs was refused, null while one is unanswered, undefined while
 * nothing is known or no provider is in use. */
export function useAgreedFor(purpose: AiPurpose): boolean | null | undefined {
  const { data } = useAiProviders();
  const needed = data?.filter((p) => p.purposes.includes(purpose));
  if (!needed || needed.length === 0) return undefined;
  if (needed.some((p) => p.agreed === false)) return false;
  return needed.some((p) => p.agreed === null) ? null : true;
}

export function useAnswerAiProviders() {
  const qc = useQueryClient();
  const { push } = useToast();
  return useMutation({
    mutationFn: ({ providers, agreed }: { providers: AiProvider[]; agreed: boolean }) =>
      api.aiProviders.answer(Object.fromEntries(providers.map((p) => [p.address, agreed]))),
    onSuccess: (now) => qc.setQueryData(aiProviderKeys.mine, now),
    onError: () => push("Your answer could not be saved. Please try again.", "error"),
    // The provider may have changed under the question: then the new one is asked.
    onSettled: (_now, err) => {
      if (err) void qc.invalidateQueries({ queryKey: aiProviderKeys.mine });
      void qc.invalidateQueries({ queryKey: assistantKeys.state });
    },
  });
}

export function useAiProviderUsage() {
  return useQuery({ queryKey: aiProviderKeys.usage, queryFn: () => api.admin.aiProviderUsage() });
}

/** What saving these changes would mean for the people here. */
export function useAiProviderPreview(changes: SettingsChanges) {
  return useQuery({
    queryKey: aiProviderKeys.preview(changes),
    queryFn: () => api.admin.previewAiProviderUsage(changes),
    enabled: Object.keys(changes).length > 0,
    placeholderData: (before) => before,
    retry: false,
  });
}

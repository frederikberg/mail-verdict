/** The person's own assistant settings -- Ask before changes, technical
 * details, the provider notice -- read and written through the ordinary
 * settings API, so every device follows through `settings.changed`. A
 * switch moves at once and goes back, with a message, if the write fails. */

import { useCallback } from "react";
import { useQueryClient } from "@tanstack/react-query";

import { settingsKeys, useSettings } from "@/hooks/use-settings";
import { useToast } from "@/hooks/use-toast";
import { api } from "@/lib/api";

export type AssistantUserSetting = "ask_before_changes" | "show_technical_details" | "provider_notice_acknowledged";

export function useAssistantUserSettings() {
  const qc = useQueryClient();
  const { push } = useToast();
  const { data, isSuccess } = useSettings("assistant");
  const key = settingsKeys.category("assistant");

  const set = useCallback(
    async (name: AssistantUserSetting, value: boolean) => {
      const before = qc.getQueryData<Record<string, unknown>>(key);
      qc.setQueryData<Record<string, unknown>>(key, (d) => ({ ...(d ?? {}), [name]: value }));
      try {
        const saved = await api.settings.update("assistant", { [name]: value });
        qc.setQueryData(key, saved);
      } catch (err) {
        qc.setQueryData(key, before);
        push(`Could not save the setting: ${err instanceof Error ? err.message : "unknown error"}`, "error");
      }
    },
    [qc, key, push],
  );

  return {
    loaded: isSuccess,
    askBeforeChanges: data?.ask_before_changes === true,
    technical: data?.show_technical_details === true,
    noticeAcknowledged: data?.provider_notice_acknowledged === true,
    set,
  };
}

"use client";

/**
 * The administrator's view of the assistant: per person whether they have
 * it, their monthly allowance and what they used, and the instance-wide
 * web lookup. Amounts only -- no admin screen shows a chat.
 */

import { useState } from "react";
import { Loader2, Sparkles } from "lucide-react";

import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { FieldRow, SectionCard } from "@/components/settings/blocks";
import { AllowanceBar } from "@/components/assistant/allowance-bar";
import { useAdminAssistantUsers, useUpdateAdminAssistantUser } from "@/hooks/use-assistant";
import { useSettings, useUpdateSettings } from "@/hooks/use-settings";
import { useToast } from "@/hooks/use-toast";
import { SETUP_IS_FREE, euroAmount, tokenAmount } from "@/lib/assistant/words";
import type { AdminAssistantUser } from "@/types/assistant";

function AllowanceField({ user }: { user: AdminAssistantUser }) {
  const update = useUpdateAdminAssistantUser();
  const { push } = useToast();
  const [draft, setDraft] = useState<string | null>(null);
  const shown = draft ?? (user.monthly_allowance_tokens == null ? "" : String(user.monthly_allowance_tokens));

  const commit = () => {
    if (draft === null) return;
    const trimmed = draft.trim();
    const current = user.monthly_allowance_tokens == null ? "" : String(user.monthly_allowance_tokens);
    if (trimmed === current) {
      setDraft(null);
      return;
    }
    const tokens = Number(trimmed);
    if (trimmed !== "" && (!Number.isInteger(tokens) || tokens < 0)) {
      push("An allowance is a whole number of tokens, 0 for no limit, or empty for the default.", "error");
      return;
    }
    update.mutate(
      { userId: user.user_id, data: trimmed === "" ? { use_default: true } : { monthly_allowance_tokens: tokens } },
      {
        onSuccess: () => setDraft(null),
        onError: (err) => push(`Could not save ${user.display_name}'s allowance: ${err.message}`, "error"),
      },
    );
  };

  return (
    <div className="flex flex-col gap-0.5">
      <span aria-hidden className="text-xs text-muted-foreground sm:hidden">
        Tokens a month
      </span>
      <Input
        inputMode="numeric"
        aria-label={`Monthly allowance of ${user.display_name}, in tokens`}
        className="h-8 w-36"
        value={shown}
        placeholder={`default, ${tokenAmount(user.effective_allowance_tokens)}`}
        disabled={!user.enabled}
        onChange={(e) => setDraft(e.target.value)}
        onBlur={commit}
        onKeyDown={(e) => {
          if (e.key === "Enter") e.currentTarget.blur();
          if (e.key === "Escape") setDraft(null);
        }}
      />
      <span className="text-[11px] text-muted-foreground">
        last month {tokenAmount(user.used_tokens_last_month)}, {euroAmount(user.used_eur_last_month)}
      </span>
    </div>
  );
}

function UserLine({ user }: { user: AdminAssistantUser }) {
  const update = useUpdateAdminAssistantUser();
  const { push } = useToast();
  const limit = user.effective_allowance_tokens;
  const fraction = limit > 0 ? user.used_tokens_this_month / limit : 0;
  return (
    <div className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-x-4 gap-y-2 border-b px-3 py-3 last:border-b-0 sm:grid-cols-[minmax(0,1fr)_auto_auto_12rem]">
      <span className="min-w-0 truncate text-sm font-medium">{user.display_name}</span>
      {/* On a phone the table's heading row is hidden, so the switch and
          the field carry their own small heading there. Not a <label>: the
          switch would take its name from it and lose the person's. */}
      <div className="flex items-center gap-2">
        <span aria-hidden className="text-xs text-muted-foreground sm:hidden">
          Assistant
        </span>
        <Switch
          aria-label={`Assistant for ${user.display_name}`}
          checked={user.enabled}
          disabled={update.isPending}
          onCheckedChange={(enabled: boolean) =>
            update.mutate(
              { userId: user.user_id, data: { enabled } },
              { onError: (err) => push(`Could not change it for ${user.display_name}: ${err.message}`, "error") },
            )
          }
        />
      </div>
      <AllowanceField user={user} />
      <div className="flex flex-col gap-1">
        {user.enabled && user.own_key ? (
          <span className="text-xs text-muted-foreground">
            Own key, no limit; {tokenAmount(user.used_tokens_this_month)} ({euroAmount(user.used_eur_this_month)}) on this server's key this month
          </span>
        ) : user.enabled ? (
          <>
            {limit > 0 ? (
              <AllowanceBar usedFraction={fraction} label={`${user.display_name}'s use this month`} />
            ) : null}
            <span className="text-xs text-muted-foreground">
              {tokenAmount(user.used_tokens_this_month)} this month
              {limit > 0 ? ` of ${tokenAmount(limit)}` : ", no limit"}, {euroAmount(user.used_eur_this_month)}
            </span>
          </>
        ) : (
          <span className="text-xs text-muted-foreground">off</span>
        )}
      </div>
    </div>
  );
}

export function AdminAssistantUsage() {
  const { data: users, isLoading, error } = useAdminAssistantUsers();
  const { data: settings } = useSettings("assistant");
  const updateSettings = useUpdateSettings();
  const webLookup = settings?.web_lookup_enabled === true;
  const defaultAllowance = typeof settings?.default_monthly_allowance_tokens === "number" ? settings.default_monthly_allowance_tokens : null;

  return (
    <SectionCard
      icon={Sparkles}
      title="Assistant"
      description={`Who can use the assistant and how many tokens a month their chats may use, paid by this instance's key; euros are estimated from the tokens and the prices in the server's configuration. While the assistant runs on Anthropic, someone with their own Anthropic key pays for their chats themselves and has no limit. ${SETUP_IS_FREE} You see amounts, never chats.`}
    >
      <FieldRow
        inline
        label="Web lookup"
        htmlFor="assistant-web-lookup"
        help="Lets the assistant search the web, through the AI provider's own search; only Anthropic has one. Each query leaves this server and is shown in the chat."
      >
        <Switch
          id="assistant-web-lookup"
          checked={webLookup}
          disabled={!settings || updateSettings.isPending}
          onCheckedChange={(checked: boolean) =>
            updateSettings.mutate({ category: "assistant", data: { web_lookup_enabled: checked } })
          }
        />
      </FieldRow>
      {defaultAllowance !== null && (
        <p className="text-xs text-muted-foreground">
          Default allowance: {defaultAllowance === 0 ? "no limit" : `${tokenAmount(defaultAllowance)} tokens a month`} (Models,
          Assistant). An empty field uses it; 0 means no limit.
        </p>
      )}
      {isLoading && <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" />}
      {error && !users && <p className="text-sm text-destructive">Could not load: {error.message}</p>}
      {users && (
        <div className="overflow-hidden rounded-lg ring-1 ring-foreground/10">
          <div className="hidden grid-cols-[minmax(0,1fr)_auto_auto_12rem] gap-x-4 border-b bg-muted/40 px-3 py-1.5 text-xs font-medium text-muted-foreground sm:grid">
            <span>Person</span>
            <span>On</span>
            <span>Tokens a month</span>
            <span>This month</span>
          </div>
          {users.map((user) => (
            <UserLine key={user.user_id} user={user} />
          ))}
        </div>
      )}
    </SectionCard>
  );
}

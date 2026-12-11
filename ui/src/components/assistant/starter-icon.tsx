"use client";

import { Filter, Mail, Plug, Sparkles } from "lucide-react";

import { starterLabel } from "@/lib/assistant/chats";

/** How a chat started: sparkle for a blank chat, plug for an account
 * setup, funnel for a rule, envelope for a chat about a mail. */
export function StarterIcon({ kind, className }: { kind: string; className?: string }) {
  const label = starterLabel(kind);
  const Icon =
    kind === "setup_mail" || kind === "setup_dav" || kind === "fix_account"
      ? Plug
      : kind === "rule"
        ? Filter
        : kind === "mail"
          ? Mail
          : Sparkles;
  return (
    <span title={label} className="inline-flex shrink-0">
      <Icon aria-hidden className={className} />
      <span className="sr-only">{label}</span>
    </span>
  );
}

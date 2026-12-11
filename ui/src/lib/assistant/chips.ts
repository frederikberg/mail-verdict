/**
 * What pressing a chip does. A chip is a pointer the server labelled from
 * the real thing, so the client only decides where it opens: beside the
 * chat (the preview column, or a sheet on a phone), on another page, or
 * nowhere. A chip of a kind this client does not know, and a chip whose
 * thing is gone, open nothing.
 */

import type { Chip } from "@/types/assistant";

export type PreviewTarget =
  | { kind: "mail"; id: string; accountId: string | null; folderId: string | null }
  | { kind: "event"; chip: Chip }
  | { kind: "contact"; id: string }
  | { kind: "order"; id: string }
  | { kind: "rule"; chip: Chip };

export type ChipAction =
  | { type: "preview"; target: PreviewTarget }
  | { type: "navigate"; href: string }
  | { type: "link"; url: string }
  | { type: "secret"; name: string }
  | { type: "none" };

/** A web address a link chip may open: http(s) only. */
export function safeWebUrl(url: string | null | undefined): string | null {
  if (!url) return null;
  try {
    const parsed = new URL(url);
    return parsed.protocol === "http:" || parsed.protocol === "https:" ? parsed.href : null;
  } catch {
    return null;
  }
}

export function chipAction(chip: Chip): ChipAction {
  if (chip.missing) return { type: "none" };
  switch (chip.kind) {
    case "mail":
    case "thread":
      return {
        type: "preview",
        target: {
          kind: "mail",
          id: chip.id,
          accountId: chip.account_id ?? null,
          folderId: chip.folder_id ?? null,
        },
      };
    case "event":
      return { type: "preview", target: { kind: "event", chip } };
    case "contact":
      return { type: "preview", target: { kind: "contact", id: chip.id } };
    case "order":
      return { type: "preview", target: { kind: "order", id: chip.id } };
    case "rule":
      return { type: "preview", target: { kind: "rule", chip } };
    case "folder":
      return chip.account_id
        ? { type: "navigate", href: `/?account=${encodeURIComponent(chip.account_id)}&folder=${encodeURIComponent(chip.id)}` }
        : { type: "none" };
    case "account":
      return { type: "navigate", href: "/settings/accounts" };
    case "calendar":
      return { type: "navigate", href: "/calendar" };
    case "addressbook":
      return { type: "navigate", href: "/contacts" };
    case "secret":
      return { type: "secret", name: chip.id };
    case "link": {
      const url = safeWebUrl(chip.url);
      return url ? { type: "link", url } : { type: "none" };
    }
    default:
      return { type: "none" };
  }
}

/** The key a preview target is identified by: the same thing opened twice
 * is one preview, not a new one. */
export function previewKey(target: PreviewTarget): string {
  switch (target.kind) {
    case "event":
      return `event:${target.chip.id}:${target.chip.recurrence_id ?? ""}`;
    case "rule":
      return `rule:${target.chip.id}`;
    default:
      return `${target.kind}:${target.id}`;
  }
}

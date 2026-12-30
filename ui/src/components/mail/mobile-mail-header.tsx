"use client";

/**
 * The phone list's own top bar: which account and folder is open, since
 * nothing else on screen says so, and a tap opens the same sidebar sheet
 * the hamburger button does -- a second, more discoverable route to it
 * that also names where you already are.
 */

import { useAtomValue } from "jotai";
import { ChevronDown } from "lucide-react";
import { useSidebar } from "@/components/ui/sidebar";
import { useAccount, useAccounts } from "@/hooks/use-accounts";
import { useFolders } from "@/hooks/use-folders";
import { useUnifiedFolders } from "@/hooks/use-unified-view";
import { folderDisplayName } from "@/lib/folders";
import {
  isUnifiedViewAtom,
  selectedAccountIdAtom,
  selectedFolderIdAtom,
  selectedUnifiedFolderAtom,
} from "@/lib/atoms";

export function MobileMailHeader() {
  const { toggleSidebar } = useSidebar();
  const isUnifiedView = useAtomValue(isUnifiedViewAtom);
  const accountId = useAtomValue(selectedAccountIdAtom);
  const folderId = useAtomValue(selectedFolderIdAtom);
  const unifiedViewName = useAtomValue(selectedUnifiedFolderAtom);

  const { data: account } = useAccount(isUnifiedView ? null : accountId);
  const { data: accounts } = useAccounts();
  const { data: folders } = useFolders(isUnifiedView ? null : accountId);
  const { data: unifiedFolders } = useUnifiedFolders();

  const folder = folders?.find((f) => f.id === folderId);
  const unifiedView = unifiedFolders?.find((v) => v.unified_name === unifiedViewName);

  const emoji = isUnifiedView ? unifiedView?.emoji : account?.emoji;
  const name = isUnifiedView ? (unifiedViewName ?? "Mail") : folder ? folderDisplayName(folder) : "Mail";
  // With more than one mailbox, the folder alone does not say which is open.
  const title = !isUnifiedView && account && (accounts?.length ?? 0) > 1 ? `${name} · ${account.name}` : name;

  return (
    <button
      type="button"
      onClick={toggleSidebar}
      className="flex w-full items-center gap-1.5 border-b px-3 py-2 text-left active:bg-accent/50"
      aria-label={`${title} -- open accounts and folders`}
    >
      {emoji && <span className="text-base leading-none">{emoji}</span>}
      <span className="min-w-0 flex-1 truncate text-sm font-medium">{title}</span>
      <ChevronDown className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
    </button>
  );
}

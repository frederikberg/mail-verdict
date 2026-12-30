"use client";

import { Suspense, memo, useCallback, useEffect, useMemo, useRef } from "react";
import { useAtom, useSetAtom } from "jotai";
import {
  Inbox,
  Send,
  Trash2,
  Archive,
  AlertTriangle,
  Contact,
  FileEdit,
  Folder,
  Layers,
  Mail,
  Package,
  Settings,
  Search,
  ShieldAlert,
  UserCircle,
  ChevronDown,
  RefreshCw,
  Snowflake,
  Wrench,
  Zap,
  PenSquare,
} from "lucide-react";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { FolderTotal } from "@/components/sidebar/folder-total";
import { useSettings } from "@/hooks/use-settings";
import { Truncate } from "@/components/ui/truncate";
import { folderDisplayName } from "@/lib/folders";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import {
  Sidebar,
  SidebarContent,
  SidebarFooter,
  SidebarGroup,
  SidebarGroupContent,
  SidebarGroupLabel,
  SidebarHeader,
  SidebarMenu,
  SidebarMenuButton,
  SidebarMenuItem,
  useSidebar,
} from "@/components/ui/sidebar";

import { DroppableFolder } from "@/components/sidebar/droppable-folder";
import { FolderManageDialog } from "@/components/sidebar/folder-manage-dialog";
import { FolderRowMenu } from "@/components/sidebar/folder-row-menu";
import { CalendarSidebar } from "@/components/calendar/calendar-sidebar";
import { AssistantNavItem, AssistantSidebarChats } from "@/components/assistant/sidebar-parts";
import { CalendarNavItem } from "@/components/calendar/calendar-nav-item";
import { ClientOnly } from "@/components/client-only";
import { NotificationBell } from "@/components/layout/notification-bell";
import { useAccounts } from "@/hooks/use-accounts";
import { useFolders } from "@/hooks/use-folders";
import { useFolderOrder } from "@/hooks/use-folder-order";
import { useUnifiedFolders } from "@/hooks/use-unified-view";
import { useMarkAccountView } from "@/hooks/use-open-message";
import { useIsAdmin } from "@/hooks/use-me";
import {
  isUnifiedViewAtom,
  composeIntentAtom,
  requestSelectMailAtom,
  selectedAccountIdAtom,
  selectedFolderIdAtom,
  selectedUnifiedFolderAtom,
} from "@/lib/atoms";
import type {
  AccountResponse,
  FolderResponse,
  FolderOrderItem,
  UnifiedFolderResponse,
} from "@/types/api";

/** Accounts and shortcuts keep their own addresses and open as Settings
 * categories, so the sidebar entry lights up for them too. */
function isSettingsPath(pathname: string): boolean {
  return pathname.startsWith("/settings") || pathname === "/accounts" || pathname === "/shortcuts";
}

function isAdminPath(pathname: string): boolean {
  return pathname.startsWith("/admin") || pathname === "/pipeline";
}

const SPECIAL_USE_ICONS: Record<string, typeof Inbox> = {
  inbox: Inbox,
  sent: Send,
  trash: Trash2,
  archive: Archive,
  junk: AlertTriangle,
  drafts: FileEdit,
};

const SPECIAL_USE_ORDER = [
  "inbox",
  "drafts",
  "sent",
  "archive",
  "junk",
  "trash",
];

function sortFolders(folders: FolderResponse[]): FolderResponse[] {
  const special = folders.filter((f) => f.special_use);
  const regular = folders.filter((f) => !f.special_use);

  special.sort((a, b) => {
    const ai = SPECIAL_USE_ORDER.indexOf(a.special_use!);
    const bi = SPECIAL_USE_ORDER.indexOf(b.special_use!);
    return (ai === -1 ? 99 : ai) - (bi === -1 ? 99 : bi);
  });

  regular.sort((a, b) => a.imap_name.localeCompare(b.imap_name));

  return [...special, ...regular];
}

function getFolderIcon(folder: FolderResponse | FolderOrderItem) {
  if ("kind" in folder && folder.kind === "glacier") return Snowflake;
  const specialUse = "special_use" in folder ? folder.special_use : null;
  if (specialUse && SPECIAL_USE_ICONS[specialUse]) {
    return SPECIAL_USE_ICONS[specialUse];
  }
  return Folder;
}

/** Which accounts feed a merged unified folder, deduplicated -- a folder
 * called "Inbox" the same way on three accounts merges into one row, and
 * this is the only place that row still says which accounts those were.
 * The tooltip already carried a bare count; this is what makes it visible
 * without hovering, in the same emoji-badge language the unified mail
 * list uses for the same purpose (unified-mail-item.tsx). */
function getContributingAccounts(
  uf: UnifiedFolderResponse,
  accounts: AccountResponse[] | undefined,
): AccountResponse[] {
  if (!accounts) return [];
  const seen = new Set<string>();
  const result: AccountResponse[] = [];
  for (const f of uf.folders) {
    if (seen.has(f.account_id)) continue;
    seen.add(f.account_id);
    const account = accounts.find((a) => a.id === f.account_id);
    if (account) result.push(account);
  }
  return result;
}

// The sidebar re-renders whenever a folder count, the selection or the route
// changes; these take nothing from it that changes then, so they sit those
// renders out.
const SidebarNotificationBell = memo(NotificationBell);
const SidebarFolderManageDialog = memo(FolderManageDialog);

interface FolderRowProps {
  accountId: string | null;
  folderId: string;
  name: string;
  imapName: string;
  icon: typeof Inbox;
  isActive: boolean;
  badgeCount: number;
  totalCount: number;
  showTotal: boolean;
  isGlacier: boolean;
  onSelect: (folderId: string) => void;
}

/** One folder of an account, re-rendered only when its own props change --
 * a count changing in one folder leaves every other row alone. */
function FolderRowImpl({
  accountId, folderId, name, imapName, icon: Icon, isActive, badgeCount, totalCount, showTotal,
  isGlacier, onSelect,
}: FolderRowProps) {
  return (
    <DroppableFolder folderId={folderId} folderName={name}>
      <SidebarMenuItem className="flex items-center gap-1">
        <SidebarMenuButton isActive={isActive} onClick={() => onSelect(folderId)} tooltip={imapName}>
          <Icon className="h-4 w-4" />
          <Truncate text={name} className="flex-1" />
        </SidebarMenuButton>
        {accountId && (
          <FolderRowMenu
            accountId={accountId}
            folderId={folderId}
            folderName={name}
            badgeCount={badgeCount}
            totalCount={totalCount}
            showTotal={showTotal}
            isGlacier={isGlacier}
          />
        )}
      </SidebarMenuItem>
    </DroppableFolder>
  );
}

const FolderRow = memo(FolderRowImpl);

/** One unified view, re-rendered only when its own props change. */
function UnifiedFolderRowImpl({
  view: uf,
  accounts,
  isActive,
  showTotal,
  onSelect,
}: {
  view: UnifiedFolderResponse;
  accounts: AccountResponse[] | undefined;
  isActive: boolean;
  showTotal: boolean;
  onSelect: (folderName: string) => void;
}) {
  const folderMapping = useMemo(
    () => uf.folders.map((f) => ({ account_id: f.account_id, folder_id: f.folder_id })),
    [uf.folders],
  );
  const contributing = getContributingAccounts(uf, accounts);
  return (
    <DroppableFolder
      folderId={folderMapping[0]?.folder_id ?? uf.unified_name}
      folderName={uf.unified_name}
      folderMapping={folderMapping}
    >
      <SidebarMenuItem>
        <SidebarMenuButton
          isActive={isActive}
          onClick={() => onSelect(uf.unified_name)}
          tooltip={`${uf.unified_name} (${uf.folders.length} folder${uf.folders.length === 1 ? "" : "s"})`}
        >
          {uf.emoji ? (
            <span
              data-testid="unified-view-emoji"
              aria-hidden
              className="flex h-4 w-4 shrink-0 items-center justify-center text-sm leading-none"
            >
              {uf.emoji}
            </span>
          ) : (
            <Layers className="h-4 w-4" />
          )}
          <Truncate text={uf.unified_name} className="flex-1" />
          {/* Which accounts merged into this row -- the
              tooltip above only ever gave a count, not
              visible without hovering. */}
          {contributing.length > 1 && (
            <span className="flex shrink-0 items-center -space-x-1 group-data-[collapsible=icon]:hidden">
              {contributing.map((a) => (
                <span
                  key={a.id}
                  title={a.name}
                  className="text-[11px] leading-none"
                >
                  {a.emoji ?? "✉️"}
                </span>
              ))}
            </span>
          )}
          {(uf.unread_count > 0 || showTotal) && (
            <span className="ml-auto flex shrink-0 items-center gap-1.5">
              {uf.unread_count > 0 && (
                <Badge variant="secondary" className="h-5 min-w-5 justify-center px-1 text-xs">
                  {uf.unread_count}
                </Badge>
              )}
              {showTotal && <FolderTotal count={uf.total_count} />}
            </span>
          )}
        </SidebarMenuButton>
      </SidebarMenuItem>
    </DroppableFolder>
  );
}

const UnifiedFolderRow = memo(UnifiedFolderRowImpl);

/**
 * Drafts never carry an unread state, so the unread-count badge that every
 * other folder uses is always zero there -- show the total instead, which
 * is what tells you a draft is sitting unsent.
 */
function getFolderBadgeCount(folder: FolderResponse | FolderOrderItem): number {
  return folder.special_use === "drafts" ? folder.total_count : folder.unread_count;
}

export function AppSidebar() {
  const isAdmin = useIsAdmin();
  const pathname = usePathname();
  const router = useRouter();
  const isCalendarRoute = pathname.startsWith("/calendar");
  const isAssistantRoute = pathname.startsWith("/assistant");
  const isMailRoute = pathname === "/";
  const [selectedAccountId, setSelectedAccountId] = useAtom(
    selectedAccountIdAtom,
  );
  const [selectedFolderId, setSelectedFolderId] = useAtom(
    selectedFolderIdAtom,
  );
  const requestSelectMail = useSetAtom(requestSelectMailAtom);
  const setComposeIntent = useSetAtom(composeIntentAtom);
  const { setOpenMobile } = useSidebar();
  const [selectedUnifiedFolder, setSelectedUnifiedFolder] = useAtom(
    selectedUnifiedFolderAtom,
  );
  const isUnified = useAtom(isUnifiedViewAtom)[0];
  const { data: accounts } = useAccounts();
  // One subscriber for every row; a settings.changed event refetches it,
  // so turning it on elsewhere shows here without a reload.
  const showTotals = useSettings("mail").data?.show_folder_totals === true;
  const { data: folders, isPlaceholderData: foldersArePlaceholder } = useFolders(
    isUnified ? null : selectedAccountId,
  );
  const { data: folderOrderData } = useFolderOrder(
    isUnified ? null : selectedAccountId,
  );
  const { data: unifiedFolders } = useUnifiedFolders();
  const markAccountView = useMarkAccountView();

  // On a phone the sidebar is a sheet over the page: any choice of where to go
  // closes it. Choosing the account is not one -- its folders are picked next.
  const { setOpenMobile: setSheetOpen } = useSidebar();
  const closeSheet = useCallback(() => setSheetOpen(false), [setSheetOpen]);
  useEffect(() => closeSheet(), [pathname, closeSheet]);

  const currentAccount = isUnified
    ? null
    : accounts?.find((a) => a.id === selectedAccountId) ?? null;

  // Auto-select the first account if none is selected -- including a
  // selection restored from a previous session (see
  // initialMailboxSelection() in atoms.ts) naming an account that no
  // longer exists, which reads identically to none being selected from
  // this effect's own point of view.
  useEffect(() => {
    if (isUnified || !accounts?.length) return;
    const exists = selectedAccountId != null && accounts.some((a) => a.id === selectedAccountId);
    if (!exists) setSelectedAccountId(accounts[0].id);
  }, [isUnified, selectedAccountId, accounts, setSelectedAccountId]);

  // Use custom folder order if available, with visibility filtering. INBOX
  // always leads regardless of the saved order -- the API's default order
  // (before anyone has dragged a folder) is alphabetical, which buries it.
  const orderedFolders = useMemo<FolderOrderItem[] | null>(() => {
    if (!folderOrderData?.folders) return null;
    const visible = folderOrderData.folders.filter((f) => f.is_visible);
    const inboxIndex = visible.findIndex((f) => f.special_use === "inbox");
    if (inboxIndex <= 0) return visible;
    const [inbox] = visible.splice(inboxIndex, 1);
    return [inbox, ...visible];
  }, [folderOrderData]);

  // Fallback to legacy sorted folders (visible ones only)
  const sortedFolders = useMemo(
    () => (folders ? sortFolders(folders.filter((f) => f.is_visible)) : []),
    [folders],
  );

  // Auto-select inbox folder when account changes or folders load -- or
  // when a folder id restored from a previous session (see
  // initialMailboxSelection() in atoms.ts) no longer exists in this
  // account, which this effect treats the same as none being selected.
  // Every in-session account switch already clears selectedFolderId to
  // null itself (the account switcher, handleUnifiedFolderSelect), so
  // this validity check only ever fires for a stale restored id, never
  // for an ordinary switch still carrying the previous account's folder.
  //
  // `useFolders` keeps the previous account's folders as placeholder data
  // while the new account's request is in flight, so the fallback branch
  // below must not act on it -- it belongs to the account that was
  // selected a moment ago, not the one selected now. `useFolderOrder` has
  // no such placeholder: it returns undefined for an account it hasn't
  // fetched yet, so `orderedFolders` is never stale for the wrong account.
  //
  // Whether the selected folder still exists is asked of the account's
  // whole folder list, never of the visible subset the sidebar draws: a
  // hidden folder is a real folder a message can be opened in -- from a
  // search result, "Show in folder", a link or a notification -- and
  // reading it as gone would pull the list back to the inbox underneath
  // the message that was just opened.
  useEffect(() => {
    if (isUnified) return;
    const known = folderOrderData?.folders ?? folders ?? [];
    const selectionExists =
      selectedFolderId != null &&
      known.some((f) => ("folder_id" in f ? f.folder_id : f.id) === selectedFolderId);

    if (orderedFolders && orderedFolders.length > 0) {
      if (selectionExists) return;
      const inbox = orderedFolders.find((f) => f.special_use === "inbox");
      setSelectedFolderId(inbox ? inbox.folder_id : orderedFolders[0].folder_id);
    } else if (sortedFolders.length > 0 && !foldersArePlaceholder) {
      if (selectionExists) return;
      const inbox = sortedFolders.find((f) => f.special_use === "inbox");
      setSelectedFolderId(inbox ? inbox.id : sortedFolders[0].id);
    }
  }, [
    isUnified,
    selectedFolderId,
    folderOrderData,
    folders,
    orderedFolders,
    sortedFolders,
    foldersArePlaceholder,
    setSelectedFolderId,
  ]);

  // Auto-select the first unified folder when switching into the unified
  // view -- without this, the list area reads "No messages in this
  // folder" (the same empty state a genuinely empty folder shows) rather
  // than the honest "nothing chosen yet" it actually is, until the reader
  // clicks one by hand. Also fires for a unified view name restored from a
  // previous session (initialMailboxSelection() in atoms.ts) that no
  // longer exists -- renamed or every one of its folders removed.
  useEffect(() => {
    if (!isUnified || !unifiedFolders || unifiedFolders.length === 0) return;
    if (unifiedFolders.some((f) => f.unified_name === selectedUnifiedFolder)) return;
    setSelectedUnifiedFolder(unifiedFolders[0].unified_name);
  }, [isUnified, selectedUnifiedFolder, unifiedFolders, setSelectedUnifiedFolder]);

  /** Select a folder and navigate to the mail view if on a different page. */
  const handleFolderSelect = (folderId: string) => {
    closeSheet();
    markAccountView();
    setSelectedFolderId(folderId);
    requestSelectMail(null);
    if (pathname !== "/") {
      router.push("/");
    }
  };

  /** Select a unified folder and navigate to the mail view if on a different page. */
  const handleUnifiedFolderSelect = (folderName: string) => {
    closeSheet();
    setSelectedUnifiedFolder(folderName);
    setSelectedFolderId(null);
    requestSelectMail(null);
    if (pathname !== "/") {
      router.push("/");
    }
  };

  // The rows are memoized, so the select handlers reach them as stable
  // functions reading the current ones when called.
  const selectHandlersRef = useRef({ handleFolderSelect, handleUnifiedFolderSelect });
  selectHandlersRef.current = { handleFolderSelect, handleUnifiedFolderSelect };
  const selectFolder = useCallback(
    (folderId: string) => selectHandlersRef.current.handleFolderSelect(folderId), [],
  );
  const selectUnifiedFolder = useCallback(
    (folderName: string) => selectHandlersRef.current.handleUnifiedFolderSelect(folderName), [],
  );

  // Client-only: every selection below can start from a value restored
  // out of localStorage (initialMailboxSelection, atoms.ts), which the
  // static export's prerender cannot see. Rendering the same markup on
  // both sides is impossible then, and a hydration mismatch here throws
  // away the tree along with the handlers attached to it.
  return (
    <ClientOnly>
    <Sidebar collapsible="icon">
      <SidebarHeader>
        <SidebarMenu>
          <SidebarMenuItem className="flex items-center gap-1">
            <DropdownMenu>
              <DropdownMenuTrigger
                render={
                  <SidebarMenuButton className="w-full justify-between" />
                }
              >
                <div className="flex items-center gap-2">
                  {isUnified ? (
                    <Layers className="h-4 w-4" />
                  ) : currentAccount?.emoji ? (
                    <span className="text-sm">{currentAccount.emoji}</span>
                  ) : (
                    <Mail className="h-4 w-4" />
                  )}
                  <Truncate
                    text={isUnified ? "Unified View" : currentAccount?.name ?? "Select Account"}
                  />
                </div>
                <ChevronDown className="h-4 w-4 opacity-50" />
              </DropdownMenuTrigger>
              <DropdownMenuContent align="start" className="w-56">
                <DropdownMenuItem
                  onClick={() => {
                    setSelectedAccountId("unified");
                    setSelectedFolderId(null);
                    requestSelectMail(null);
                    setSelectedUnifiedFolder(null);
                  }}
                >
                  <Layers className="mr-2 h-4 w-4" />
                  <span>Unified View</span>
                  {isUnified && (
                    <span className="ml-auto text-xs text-muted-foreground">
                      current
                    </span>
                  )}
                </DropdownMenuItem>
                {accounts?.map((account) => (
                  <DropdownMenuItem
                    key={account.id}
                    onClick={() => {
                      markAccountView();
                      setSelectedAccountId(account.id);
                      setSelectedFolderId(null);
                      requestSelectMail(null);
                      setSelectedUnifiedFolder(null);
                    }}
                  >
                    {account.emoji ? (
                      <span className="mr-2 text-sm">{account.emoji}</span>
                    ) : (
                      <UserCircle className="mr-2 h-4 w-4" />
                    )}
                    <Truncate text={account.name} />
                    {account.id === selectedAccountId && !isUnified && (
                      <span className="ml-auto text-xs text-muted-foreground">
                        current
                      </span>
                    )}
                  </DropdownMenuItem>
                ))}
              </DropdownMenuContent>
            </DropdownMenu>
            <div className="flex items-center gap-1 group-data-[collapsible=icon]:hidden">
              <SidebarNotificationBell />
            </div>
          </SidebarMenuItem>
        </SidebarMenu>
      </SidebarHeader>

      <SidebarContent>
        <SidebarGroup>
          <SidebarGroupContent>
            <SidebarMenu>
              <SidebarMenuItem>
                <Button
                  className="w-full justify-start gap-2"
                  onClick={() => {
                    setOpenMobile(false);
                    setComposeIntent({});
                  }}
                >
                  <PenSquare className="h-4 w-4" />
                  Compose
                </Button>
              </SidebarMenuItem>
            </SidebarMenu>
          </SidebarGroupContent>
        </SidebarGroup>
        {isCalendarRoute && (
          <ClientOnly>
            {/* A mini-month grid and a per-calendar checkbox list have no
             * icon-sized form -- squeezed into the collapsed rail's width
             * they overlap and lose their labels rather than degrading
             * gracefully the way a folder's icon+tooltip does. Hiding the
             * group entirely below the icon-mode breakpoint leaves the
             * rail readable; expanding the rail is what gets them back,
             * same as it is for switching folders on the mail route. */}
            <div className="group-data-[collapsible=icon]:hidden">
              <CalendarSidebar />
            </div>
          </ClientOnly>
        )}
        {isAssistantRoute && (
          <ClientOnly>
            {/* Chat titles have no icon-sized form, as the calendar's list
             * has none: the collapsed rail hides them. */}
            <div className="group-data-[collapsible=icon]:hidden">
              <Suspense fallback={null}>
                <AssistantSidebarChats />
              </Suspense>
            </div>
          </ClientOnly>
        )}
        {isMailRoute && (
        <SidebarGroup>
          <SidebarGroupLabel className="flex items-center justify-between gap-2 pr-1">
            <span>{isUnified ? "Unified Folders" : "Folders"}</span>
            {!isUnified && selectedAccountId && (
              <SidebarFolderManageDialog accountId={selectedAccountId} />
            )}
          </SidebarGroupLabel>
          <SidebarGroupContent>
            <SidebarMenu>
              {isUnified
                ? /* Unified view: merged folders */
                  (unifiedFolders ?? []).map((uf) => (
                    <UnifiedFolderRow
                      key={uf.unified_name}
                      view={uf}
                      accounts={accounts}
                      isActive={selectedUnifiedFolder === uf.unified_name}
                      showTotal={showTotals}
                      onSelect={selectUnifiedFolder}
                    />
                  ))
                : /* Single-account view */
                  orderedFolders
                  ? orderedFolders.map((folder) => (
                      <FolderRow
                        key={folder.folder_id}
                        accountId={selectedAccountId}
                        folderId={folder.folder_id}
                        name={folderDisplayName(folder)}
                        imapName={folder.imap_name}
                        icon={getFolderIcon(folder)}
                        isActive={folder.folder_id === selectedFolderId}
                        badgeCount={getFolderBadgeCount(folder)}
                        totalCount={folder.total_count}
                        showTotal={showTotals && folder.special_use !== "drafts"}
                        isGlacier={folder.kind === "glacier"}
                        onSelect={selectFolder}
                      />
                    ))
                  : sortedFolders.map((folder) => (
                      <FolderRow
                        key={folder.id}
                        accountId={selectedAccountId}
                        folderId={folder.id}
                        name={folderDisplayName(folder)}
                        imapName={folder.imap_name}
                        icon={getFolderIcon(folder)}
                        isActive={folder.id === selectedFolderId}
                        badgeCount={getFolderBadgeCount(folder)}
                        totalCount={folder.total_count}
                        showTotal={showTotals && folder.special_use !== "drafts"}
                        isGlacier={folder.kind === "glacier"}
                        onSelect={selectFolder}
                      />
                    ))}
              {!isUnified && !orderedFolders && sortedFolders.length === 0 && !selectedAccountId && (
                <div className="px-4 py-3 text-sm text-muted-foreground">
                  Select an account to view folders
                </div>
              )}
              {!isUnified && !orderedFolders && sortedFolders.length === 0 && selectedAccountId && (
                <div className="flex items-center gap-2 px-4 py-3 text-sm text-muted-foreground">
                  <RefreshCw className="h-3 w-3 animate-spin" />
                  Loading folders...
                </div>
              )}
              {isUnified && (!unifiedFolders || unifiedFolders.length === 0) && (
                <div className="px-4 py-3 text-sm text-muted-foreground">
                  No unified views yet.{" "}
                  <Link href="/settings/views" className="underline">
                    Create one in Settings
                  </Link>{" "}
                  and choose which folders, from any account, it shows.
                </div>
              )}
            </SidebarMenu>
          </SidebarGroupContent>
        </SidebarGroup>
        )}
      </SidebarContent>

      <SidebarFooter
        // The entry for the page already open changes no address, and still
        // closes the sheet.
        onClick={(e) => {
          if ((e.target as Element).closest("a")) closeSheet();
        }}
      >
        <SidebarMenu>
          <SidebarMenuItem>
            <SidebarMenuButton
              render={<Link href="/search" prefetch={false} />}
              isActive={pathname === "/search"}
            >
              <Search className="h-4 w-4" />
              <span>Search</span>
            </SidebarMenuButton>
          </SidebarMenuItem>
          <SidebarMenuItem>
            <SidebarMenuButton
              render={<Link href="/" prefetch={false} />}
              isActive={pathname === "/"}
            >
              <Mail className="h-4 w-4" />
              <span>Mail</span>
            </SidebarMenuButton>
          </SidebarMenuItem>
          <AssistantNavItem active={isAssistantRoute} />
          <CalendarNavItem active={pathname.startsWith("/calendar")} />
          <SidebarMenuItem>
            <SidebarMenuButton
              render={<Link href="/contacts" prefetch={false} />}
              isActive={pathname.startsWith("/contacts")}
            >
              <Contact className="h-4 w-4" />
              <span>Contacts</span>
            </SidebarMenuButton>
          </SidebarMenuItem>
          <SidebarMenuItem>
            <SidebarMenuButton
              render={<Link href="/orders" prefetch={false} />}
              isActive={pathname === "/orders"}
            >
              <Package className="h-4 w-4" />
              <span>Orders & tickets</span>
            </SidebarMenuButton>
          </SidebarMenuItem>
          <SidebarMenuItem>
            <SidebarMenuButton
              render={<Link href="/spam-review" prefetch={false} />}
              isActive={pathname === "/spam-review"}
            >
              <ShieldAlert className="h-4 w-4" />
              <span>Spam review</span>
            </SidebarMenuButton>
          </SidebarMenuItem>
          <SidebarMenuItem>
            <SidebarMenuButton
              render={<Link href="/rules" prefetch={false} />}
              isActive={pathname === "/rules"}
            >
              <Zap className="h-4 w-4" />
              <span>Rules</span>
            </SidebarMenuButton>
          </SidebarMenuItem>
          <SidebarMenuItem>
            <SidebarMenuButton
              render={<Link href="/settings" prefetch={false} />}
              isActive={isSettingsPath(pathname)}
            >
              <Settings className="h-4 w-4" />
              <span>Settings</span>
            </SidebarMenuButton>
          </SidebarMenuItem>
          {isAdmin && (
            <SidebarMenuItem>
              <SidebarMenuButton
                render={<Link href="/admin" prefetch={false} />}
                isActive={isAdminPath(pathname)}
                className="text-amber-700 dark:text-amber-400"
              >
                <Wrench className="h-4 w-4" />
                <span>Admin</span>
              </SidebarMenuButton>
            </SidebarMenuItem>
          )}
        </SidebarMenu>
      </SidebarFooter>
    </Sidebar>
    </ClientOnly>
  );
}

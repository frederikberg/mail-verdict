"use client";

import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Collapsible } from "@base-ui/react/collapsible";
import {
  type LucideIcon,
  AtSign,
  Plus,
  Server,
  CheckCircle2,
  XCircle,
  RefreshCw,
  Trash2,
  Pencil,
  Loader2,
  ChevronDown,
  GripVertical,
  ImageOff,
  MoreVertical,
  Search,
  Zap,
  AlertCircle,
} from "lucide-react";

import { Badge } from "@/components/ui/badge";
import Link from "next/link";
import { Button, buttonVariants } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import { Switch } from "@/components/ui/switch";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";

import { FolderOrder } from "@/components/settings/folder-order";
import { ImageExceptionsList } from "@/components/settings/image-exceptions-list";
import { IdentitiesSection } from "@/components/accounts/identities-section";
import { DavAccountsSection } from "@/components/accounts/dav-account-card";
import { useKeepTyped } from "@/components/common/keep-typed";
import { EmojiPicker } from "@/components/common/emoji-picker";
import { CategoryHeader } from "@/components/settings/blocks";
import { FixWithAssistantButton } from "@/components/assistant/fix-account-button";

import {
  accountKeys,
  useAccounts,
  useCreateAccount,
  useDeleteAccount,
  useUpdateAccount,
} from "@/hooks/use-accounts";
import { useUpdateIdentity } from "@/hooks/use-identities";
import { signInFailure, signInSentence } from "@/lib/sign-in";
import { useUpdateAccountEmoji } from "@/hooks/use-account-emoji";
import { OrderCatchUpDialog } from "@/components/accounts/order-catch-up-dialog";
import { accountConnectionState, useSyncStatus, useTriggerSync } from "@/hooks/use-sync-status";
import { useToast } from "@/hooks/use-toast";
import {
  ACCOUNT_PRESETS,
  type AccountPresetId,
  presetById,
  presetConnection,
} from "@/lib/account-presets";
import { formatRelativeAgo } from "@/lib/format";
import { api } from "@/lib/api";
import { cn } from "@/lib/utils";
import type {
  AccountCreateRequest,
  AccountResponse,
  AccountUpdateRequest,
} from "@/types/api";

/** Human explanation for the IMAP extension PostIMAP is using to detect
 * changes on this account -- the raw value is protocol jargon on its own. */
function syncTierDescription(tier: string | null | undefined): string {
  switch (tier) {
    case "qresync":
      return "QRESYNC: the server reports exactly what changed, no rescan needed.";
    case "condstore":
      return "CONDSTORE: the server reports changed messages by modification time.";
    case "full":
      return "No fast change-detection extension on this server -- folders are rescanned in full.";
    default:
      return "Not yet determined.";
  }
}

const STATE_BADGES: Record<string, { variant: "default" | "secondary" | "destructive" | "outline"; label: string }> = {
  created: { variant: "outline", label: "Created" },
  syncing: { variant: "default", label: "Syncing" },
  disabled: { variant: "outline", label: "Disabled" },
  active: { variant: "secondary", label: "Active" },
  error: { variant: "destructive", label: "Error" },
};

/**
 * Collapsible section header with chevron indicator.
 */
function SectionTrigger({
  icon: Icon,
  label,
}: {
  icon: LucideIcon;
  label: string;
}) {
  return (
    <Collapsible.Trigger className="flex w-full items-center gap-2 rounded-md px-3 py-2 text-sm font-medium hover:bg-accent [&[data-panel-open]>svg:last-child]:rotate-180">
      <Icon className="h-4 w-4 text-muted-foreground" />
      <span className="flex-1 text-left">{label}</span>
      <ChevronDown className="h-4 w-4 text-muted-foreground transition-transform duration-200" />
    </Collapsible.Trigger>
  );
}

function AccountCard({
  account,
  onEdit,
}: {
  account: AccountResponse;
  onEdit: (account: AccountResponse) => void;
}) {
  const deleteAccount = useDeleteAccount();
  const updateAccount = useUpdateAccount();
  const updateEmoji = useUpdateAccountEmoji();
  const { data: syncStatus } = useSyncStatus(account.id);
  const triggerSync = useTriggerSync();
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [catchUpOpen, setCatchUpOpen] = useState(false);

  const isRetrying = accountConnectionState(account, syncStatus) === "retrying";

  const badgeInfo = isRetrying
    ? { variant: "outline" as const, label: "Retrying" }
    : (STATE_BADGES[account.state] ?? {
        variant: "outline" as const,
        label: account.state,
      });

  const lastSyncedLabel = syncStatus?.last_incr_sync
    ? `Synced ${formatRelativeAgo(syncStatus.last_incr_sync)}`
    : "Never synced";

  return (
    <Card size="sm" className="overflow-hidden">
      <Collapsible.Root open={expanded} onOpenChange={setExpanded}>
        <div className="flex items-center gap-2 px-4">
          <EmojiPicker
            currentEmoji={account.emoji}
            onSelect={(emoji) =>
              updateEmoji.mutate({ accountId: account.id, emoji })
            }
          />
          <Collapsible.Trigger
            className="group/account-trigger flex min-w-0 flex-1 items-center gap-2 rounded-md py-2.5 text-left"
            aria-label={expanded ? `Collapse ${account.name}` : `Expand ${account.name}`}
          >
            <div className="flex min-w-0 flex-col">
              <span className="truncate text-sm font-medium">{account.name}</span>
              <span className="truncate text-xs text-muted-foreground">
                {account.imap_user}
              </span>
            </div>
            <Badge variant={badgeInfo.variant} className="ml-auto shrink-0">
              {badgeInfo.label}
            </Badge>
            <span className="hidden shrink-0 text-xs text-muted-foreground sm:inline">
              {lastSyncedLabel}
            </span>
            <ChevronDown className="h-4 w-4 shrink-0 text-muted-foreground transition-transform duration-200 group-data-[panel-open]/account-trigger:rotate-180" />
          </Collapsible.Trigger>
          <DropdownMenu>
            <DropdownMenuTrigger
              render={<Button variant="ghost" size="icon-sm" />}
              aria-label={`${account.name} options`}
            >
              <MoreVertical className="h-4 w-4" />
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end">
              <DropdownMenuItem
                onClick={() => triggerSync.mutate(account.id)}
                disabled={triggerSync.isPending}
              >
                <RefreshCw className="mr-2 h-3.5 w-3.5" />
                Sync now
              </DropdownMenuItem>
              <DropdownMenuItem onClick={() => onEdit(account)}>
                <Pencil className="mr-2 h-3.5 w-3.5" />
                Edit
              </DropdownMenuItem>
              <DropdownMenuItem
                variant="destructive"
                onClick={() => setConfirmDelete(true)}
              >
                <Trash2 className="mr-2 h-3.5 w-3.5" />
                Delete
              </DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
        </div>

        <Collapsible.Panel className="overflow-hidden">
          <CardContent className="flex flex-col gap-3 border-t pt-3">
            {account.state === "error" && account.state_error && (
              <div
                className={cn(
                  "flex items-center gap-1 text-sm",
                  isRetrying ? "text-muted-foreground" : "text-destructive",
                )}
              >
                <AlertCircle className="h-3.5 w-3.5 shrink-0" />
                {isRetrying
                  ? `Reconnecting after: ${account.state_error}`
                  : account.state_error}
              </div>
            )}
            {account.state === "error" && !isRetrying && (
              <FixWithAssistantButton account={{ kind: "mail", id: account.id, name: account.name }} />
            )}

            {/* Sync toggle */}
            <div className="flex items-center justify-between">
              <Label className="text-sm">Sync enabled</Label>
              <Switch
                checked={account.is_active}
                onCheckedChange={(checked: boolean) =>
                  updateAccount.mutate({
                    id: account.id,
                    data: { is_active: checked },
                  })
                }
              />
            </div>

            <div className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-sm">
              <div className="text-muted-foreground">User</div>
              <div className="truncate">{account.imap_user}</div>
              <div className="text-muted-foreground">Server</div>
              <div className="truncate">
                {account.imap_host}:{account.imap_port}
              </div>
              {account.smtp_host && (
                <>
                  <div className="text-muted-foreground">SMTP user</div>
                  <div className="truncate">{account.smtp_user ?? account.imap_user}</div>
                  <div className="text-muted-foreground">SMTP server</div>
                  <div className="truncate">
                    {account.smtp_host}:{account.smtp_port}
                  </div>
                </>
              )}
              <div className="text-muted-foreground">Spam</div>
              <div className="flex items-center gap-1">
                {account.spam_enabled ? (
                  <CheckCircle2 className="h-3 w-3 text-green-500" />
                ) : (
                  <XCircle className="h-3 w-3 text-muted-foreground" />
                )}
                {account.spam_enabled ? "Enabled" : "Disabled"}
              </div>
              <div className="text-muted-foreground">Orders</div>
              <div className="flex items-center gap-1">
                {account.orders_enabled ? (
                  <CheckCircle2 className="h-3 w-3 text-green-500" />
                ) : (
                  <XCircle className="h-3 w-3 text-muted-foreground" />
                )}
                {account.orders_enabled ? "On" : "Off"}
                {account.orders_enabled && (
                  <Button
                    variant="ghost"
                    size="sm"
                    className="ml-2 h-6 px-2 text-xs"
                    onClick={() => setCatchUpOpen(true)}
                  >
                    <Search className="mr-1 h-3 w-3" />
                    Look through recent mail…
                  </Button>
                )}
              </div>
              <div className="text-muted-foreground">Trash retention</div>
              <div className="flex items-center gap-1">
                {account.trash_retention_days ? (
                  <CheckCircle2 className="h-3 w-3 text-green-500" />
                ) : (
                  <XCircle className="h-3 w-3 text-muted-foreground" />
                )}
                {account.trash_retention_days
                  ? `${account.trash_retention_days} days`
                  : "Off"}
              </div>
              <div className="text-muted-foreground">Junk retention</div>
              <div className="flex items-center gap-1">
                {account.junk_retention_days ? (
                  <CheckCircle2 className="h-3 w-3 text-green-500" />
                ) : (
                  <XCircle className="h-3 w-3 text-muted-foreground" />
                )}
                {account.junk_retention_days
                  ? `${account.junk_retention_days} days`
                  : "Off"}
              </div>
              <div className="text-muted-foreground">Glacier</div>
              <div className="flex items-center gap-1">
                {account.glacier_enabled ? (
                  <CheckCircle2 className="h-3 w-3 text-green-500" />
                ) : (
                  <XCircle className="h-3 w-3 text-muted-foreground" />
                )}
                {account.glacier_enabled
                  ? account.glacier_auto_days
                    ? `On, sweeps after ${account.glacier_auto_days} days`
                    : "On, manual only"
                  : "Off"}
              </div>
            </div>
            {/* Set whenever the automatic sweep's last tick considering
                this account skipped it -- some reasons never self-clear
                on their own (an unacknowledged sync failure), so this is
                the only place that says why nothing is happening once
                the days are set. */}
            {account.glacier_auto_days && account.glacier_sweep_last_refusal && (
              <div className="flex items-center gap-1 text-xs text-destructive">
                <AlertCircle className="h-3 w-3 shrink-0" />
                Glacier sweep paused: {account.glacier_sweep_last_refusal}
              </div>
            )}

            {/* Sync status */}
            {syncStatus && (
              <div className="rounded-md border p-2 text-xs text-muted-foreground">
                <div className="flex items-center justify-between">
                  <Tooltip>
                    <TooltipTrigger className="flex items-center gap-1">
                      <Zap className="h-3 w-3" />
                      {syncStatus.sync_tier ?? "pending"}
                    </TooltipTrigger>
                    <TooltipContent side="top">
                      {syncTierDescription(syncStatus.sync_tier)}
                    </TooltipContent>
                  </Tooltip>
                </div>
                {syncStatus.error_count > 0 && (
                  <div className="mt-1 flex items-center gap-1 text-destructive">
                    <AlertCircle className="h-3 w-3" />
                    {syncStatus.error_count} errors — {syncStatus.last_error}
                  </div>
                )}
                <div className="mt-1 text-[10px] opacity-70">
                  Real-time sync via IMAP IDLE &bull; Periodic fallback every 60s
                </div>
              </div>
            )}

            {/* Per-account settings sections */}
            <div className="mt-2 flex flex-col gap-1 border-t pt-3">
              <Collapsible.Root>
                <SectionTrigger icon={GripVertical} label="Folder Order & Visibility" />
                <Collapsible.Panel className="overflow-hidden">
                  <div className="px-1 pt-2">
                    <FolderOrder accountId={account.id} />
                  </div>
                </Collapsible.Panel>
              </Collapsible.Root>

              <Collapsible.Root>
                <SectionTrigger icon={ImageOff} label="Image Exceptions" />
                <Collapsible.Panel className="overflow-hidden">
                  <div className="px-1 pt-2">
                    <ImageExceptionsList accountId={account.id} />
                  </div>
                </Collapsible.Panel>
              </Collapsible.Root>

              <Collapsible.Root>
                <SectionTrigger icon={AtSign} label="Sending Identities" />
                <Collapsible.Panel className="overflow-hidden">
                  <div className="px-1 pt-2">
                    <IdentitiesSection accountId={account.id} />
                  </div>
                </Collapsible.Panel>
              </Collapsible.Root>
            </div>
          </CardContent>
        </Collapsible.Panel>
      </Collapsible.Root>

      <ConfirmDialog
        open={confirmDelete}
        onOpenChange={setConfirmDelete}
        title={`Delete "${account.name}"?`}
        description="This removes the account and its entire locally mirrored mailbox. It cannot be undone. Nothing is touched on the mail server itself — re-adding the account re-syncs everything from scratch."
        isConfirming={deleteAccount.isPending}
        onConfirm={() =>
          deleteAccount.mutate(account.id, {
            onSuccess: () => setConfirmDelete(false),
          })
        }
      />

      {account.orders_enabled && (
        <OrderCatchUpDialog
          accountId={account.id}
          open={catchUpOpen}
          onOpenChange={setCatchUpOpen}
        />
      )}
    </Card>
  );
}

export function AccountForm({
  account: editedAccount,
  onClose,
  onCancel = onClose,
}: {
  account?: AccountResponse;
  onClose: () => void;
  onCancel?: () => void;
}) {
  const createAccount = useCreateAccount();
  const updateAccount = useUpdateAccount();
  const updateIdentity = useUpdateIdentity();
  // An account just added that the server refused stays in the form, where
  // its password is corrected.
  const [added, setAdded] = useState<AccountResponse | undefined>(undefined);
  const [refused, setRefused] = useState<string | null>(null);
  const [signingIn, setSigningIn] = useState(false);
  const account = editedAccount ?? added;
  const isEditing = !!account;
  const { push: pushToast } = useToast();
  const [presetId, setPresetId] = useState<AccountPresetId | null>(null);
  const preset = presetId ? presetById(presetId) : null;

  const signIn = async (accountId: string) => {
    setSigningIn(true);
    setRefused(null);
    const failure = await signInFailure(accountId).catch(() => null);
    setSigningIn(false);
    if (failure) setRefused(signInSentence(failure));
    else onClose();
  };

  /** The name on outgoing mail: the account's own sending identity's. */
  const nameSender = async (accountId: string, name: string) => {
    const identities = await api.identities.list(accountId);
    const main = identities.find((i) => i.is_default) ?? identities[0];
    if (main) updateIdentity.mutate({ id: main.id, data: { display_name: name } });
  };

  const handleSubmit = (e: React.FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    const form = new FormData(e.currentTarget);
    const name = form.get("name") as string;
    const imap_password = ((form.get("imap_password") || form.get("app_password")) as string) || undefined;
    const sender_name = ((form.get("sender_name") as string) ?? "").trim();
    const smtp_host = (form.get("smtp_host") as string) || undefined;
    const smtp_port = form.get("smtp_port")
      ? Number(form.get("smtp_port"))
      : undefined;
    const smtp_user = (form.get("smtp_user") as string) || undefined;
    const smtp_password = (form.get("smtp_password") as string) || undefined;
    const spam_enabled = form.get("spam_enabled") === "on";
    const orders_enabled = form.get("orders_enabled") === "on";
    const trashRetentionRaw = form.get("trash_retention_days") as string;
    const trash_retention_days = trashRetentionRaw ? Number(trashRetentionRaw) : null;
    const junkRetentionRaw = form.get("junk_retention_days") as string;
    const junk_retention_days = junkRetentionRaw ? Number(junkRetentionRaw) : null;
    const glacier_enabled = form.get("glacier_enabled") === "on";
    const glacierAutoRaw = form.get("glacier_auto_days") as string;
    const glacier_auto_days = glacierAutoRaw ? Number(glacierAutoRaw) : null;

    if (isEditing) {
      // imap_host/imap_port are insert-only -- not part of this payload. The
      // login is sent only when it was edited: a PostIMAP too old to update it
      // refuses the field, so an untouched form must not carry it.
      const imap_user = ((form.get("imap_user") as string) ?? "").trim();
      const data: AccountUpdateRequest = {
        name,
        imap_user:
          imap_user && imap_user !== account.imap_user ? imap_user : undefined,
        imap_password,
        smtp_host,
        smtp_port,
        smtp_user,
        smtp_password,
        spam_enabled,
        orders_enabled,
        trash_retention_days,
        junk_retention_days,
        glacier_enabled,
        glacier_auto_days,
      };
      updateAccount.mutate(
        { id: account.id, data },
        {
          onSuccess: () => (added ? void signIn(account.id) : onClose()),
          // The most common refusal here is the glacier switch: turning
          // it off while it still holds mail is a 409 naming the count,
          // and otherwise this dialog would just sit there having
          // silently done nothing.
          onError: (err) => pushToast(`Could not update account: ${err.message}`, "error", 0),
        },
      );
    } else {
      const connection = preset
        ? presetConnection(
            preset,
            form.get("email") as string,
            form.get("app_password") as string,
          )
        : {
            imap_host: form.get("imap_host") as string,
            imap_port: Number(form.get("imap_port")),
            imap_user: form.get("imap_user") as string,
            imap_password,
            smtp_host,
            smtp_port,
            smtp_user,
            smtp_password,
          };
      const data: AccountCreateRequest = {
        name,
        ...connection,
        spam_enabled,
        orders_enabled,
        trash_retention_days,
        junk_retention_days,
      };
      createAccount.mutate(data, {
        onSuccess: (made) => {
          if (sender_name) void nameSender(made.id, sender_name);
          setAdded(made);
          void signIn(made.id);
        },
      });
    }
  };

  return (
    <form onSubmit={handleSubmit} className="flex flex-col gap-4">
      <div className="grid gap-3">
        <div className="grid gap-1.5">
          <Label htmlFor="name">Account Name</Label>
          <Input
            id="name"
            name="name"
            required
            defaultValue={account?.name}
            placeholder="My Email"
          />
        </div>
        {!editedAccount && (
          <div className="grid gap-1.5">
            <Label htmlFor="sender_name">Your name</Label>
            <Input id="sender_name" name="sender_name" autoComplete="name" placeholder="Shown to who you write to" />
          </div>
        )}
        {isEditing && (
          <p className="text-xs text-muted-foreground">
            IMAP host and port can&apos;t be changed on an existing account —
            delete and re-add it to connect to a different server.
          </p>
        )}
        {!isEditing && (
          <div className="grid gap-1.5">
            <Label id="provider-label">Provider</Label>
            <div role="group" aria-labelledby="provider-label" className="flex flex-wrap gap-2">
              {ACCOUNT_PRESETS.map((p) => (
                <Button
                  key={p.id}
                  type="button"
                  size="sm"
                  variant={presetId === p.id ? "default" : "outline"}
                  aria-pressed={presetId === p.id}
                  onClick={() => setPresetId(p.id)}
                >
                  {p.label}
                </Button>
              ))}
              <Button
                type="button"
                size="sm"
                variant={presetId === null ? "default" : "outline"}
                aria-pressed={presetId === null}
                onClick={() => setPresetId(null)}
              >
                Other server
              </Button>
            </div>
          </div>
        )}
        {preset && (
          <>
            <div className="flex flex-col gap-1.5 rounded-md border bg-muted/40 p-3 text-xs text-muted-foreground">
              <p className="font-medium text-foreground">
                {preset.label} needs an app password. {preset.prerequisite}{" "}
                <a
                  href={preset.appPasswordLink.href}
                  target="_blank"
                  rel="noreferrer"
                  className="underline"
                >
                  {preset.appPasswordLink.label}
                </a>
              </p>
              <ul className="list-disc pl-4">
                {preset.notes.map((note) => (
                  <li key={note}>{note}</li>
                ))}
              </ul>
              <p>
                Connects to {preset.imapHost}:{preset.imapPort} and{" "}
                {preset.smtpHost}:{preset.smtpPort}.
              </p>
            </div>
            <div className="grid grid-cols-2 gap-3">
              <div className="grid gap-1.5">
                <Label htmlFor="email">Email address</Label>
                <Input id="email" name="email" type="email" required />
              </div>
              <div className="grid gap-1.5">
                <Label htmlFor="app_password">App password</Label>
                <Input
                  id="app_password"
                  name="app_password"
                  type="password"
                  required
                  autoComplete="off"
                />
              </div>
            </div>
          </>
        )}
        {!preset && (
          <>
        <div className="grid grid-cols-2 gap-3">
          <div className="grid gap-1.5">
            <Label htmlFor="imap_host">IMAP Host</Label>
            <Input
              id="imap_host"
              name="imap_host"
              required={!isEditing}
              disabled={isEditing}
              defaultValue={account?.imap_host}
              placeholder="imap.example.com"
            />
          </div>
          <div className="grid gap-1.5">
            <Label htmlFor="imap_port">IMAP Port</Label>
            <Input
              id="imap_port"
              name="imap_port"
              type="number"
              required={!isEditing}
              disabled={isEditing}
              defaultValue={account?.imap_port ?? 993}
            />
          </div>
        </div>
        <div className="grid grid-cols-2 gap-3">
          <div className="grid gap-1.5">
            <Label htmlFor="imap_user">IMAP User</Label>
            <Input
              id="imap_user"
              name="imap_user"
              required={!isEditing}
              defaultValue={account?.imap_user}
              placeholder="user@example.com"
            />
          </div>
          <div className="grid gap-1.5">
            <Label htmlFor="imap_password">IMAP Password</Label>
            <Input
              id="imap_password"
              name="imap_password"
              type="password"
              placeholder={isEditing ? "(unchanged)" : ""}
            />
          </div>
        </div>
        <div className="grid grid-cols-2 gap-3">
          <div className="grid gap-1.5">
            <Label htmlFor="smtp_host">SMTP Host</Label>
            <Input
              id="smtp_host"
              name="smtp_host"
              defaultValue={account?.smtp_host ?? ""}
              placeholder="smtp.example.com"
            />
          </div>
          <div className="grid gap-1.5">
            <Label htmlFor="smtp_port">SMTP Port</Label>
            <Input
              id="smtp_port"
              name="smtp_port"
              type="number"
              defaultValue={account?.smtp_port ?? ""}
              placeholder="587"
            />
          </div>
        </div>
        <div className="grid grid-cols-2 gap-3">
          <div className="grid gap-1.5">
            <Label htmlFor="smtp_user">SMTP User</Label>
            <Input
              id="smtp_user"
              name="smtp_user"
              defaultValue={account?.smtp_user ?? ""}
            />
          </div>
          <div className="grid gap-1.5">
            <Label htmlFor="smtp_password">SMTP Password</Label>
            <Input
              id="smtp_password"
              name="smtp_password"
              type="password"
              placeholder={isEditing ? "(unchanged)" : ""}
            />
          </div>
        </div>
          </>
        )}
        <div className="flex items-center gap-2">
          <input
            id="spam_enabled"
            name="spam_enabled"
            type="checkbox"
            defaultChecked={account?.spam_enabled ?? false}
            className="h-4 w-4"
          />
          <Label htmlFor="spam_enabled">Enable spam detection</Label>
        </div>
        <div className="flex items-center gap-2">
          <input
            id="orders_enabled"
            name="orders_enabled"
            type="checkbox"
            defaultChecked={account?.orders_enabled ?? false}
            className="h-4 w-4"
          />
          <Label htmlFor="orders_enabled">Bundle orders and tickets</Label>
        </div>
        <div className="grid grid-cols-2 gap-3">
          <div className="grid gap-1.5">
            <Label htmlFor="trash_retention_days">Trash retention (days)</Label>
            <Input
              id="trash_retention_days"
              name="trash_retention_days"
              type="number"
              min={1}
              defaultValue={account?.trash_retention_days ?? ""}
              placeholder="Off"
            />
          </div>
          <div className="grid gap-1.5">
            <Label htmlFor="junk_retention_days">Junk retention (days)</Label>
            <Input
              id="junk_retention_days"
              name="junk_retention_days"
              type="number"
              min={1}
              defaultValue={account?.junk_retention_days ?? ""}
              placeholder="Off"
            />
          </div>
        </div>
        {isEditing && (
          <div className="flex flex-col gap-2 rounded-md border p-3">
            <div className="flex items-center gap-2">
              <input
                id="glacier_enabled"
                name="glacier_enabled"
                type="checkbox"
                defaultChecked={account?.glacier_enabled ?? false}
                className="h-4 w-4"
              />
              <Label htmlFor="glacier_enabled">
                Enable glacier storage
              </Label>
            </div>
            <p className="text-xs text-muted-foreground">
              A place mail can be moved to that leaves this account&apos;s mail server
              for good and lives on only here. Can&apos;t be turned off again while it
              holds anything.
            </p>
            <div className="grid gap-1.5">
              <Label htmlFor="glacier_auto_days">
                Automatically sweep archived mail after (days)
              </Label>
              <Input
                id="glacier_auto_days"
                name="glacier_auto_days"
                type="number"
                min={1}
                defaultValue={account?.glacier_auto_days ?? ""}
                placeholder="Off -- move mail into the glacier by hand only"
              />
            </div>
          </div>
        )}
      </div>
      {refused && (
        <p role="alert" className="text-sm text-destructive">{refused}</p>
      )}
      <div className="flex justify-end gap-2">
        <Button type="button" variant="outline" onClick={onCancel}>
          Cancel
        </Button>
        <Button
          type="submit"
          disabled={createAccount.isPending || updateAccount.isPending || signingIn}
        >
          {createAccount.isPending || updateAccount.isPending || signingIn ? (
            <Loader2 className="mr-1 h-4 w-4 animate-spin" />
          ) : null}
          {signingIn ? "Signing in…" : isEditing ? "Update" : "Create"}
        </Button>
      </div>
    </form>
  );
}

export function AccountsPage() {
  const { data: accounts, isLoading } = useAccounts();
  const [editingAccount, setEditingAccount] = useState<
    AccountResponse | undefined
  >(undefined);
  const [dialogOpen, setDialogOpen] = useState(false);
  const queryClient = useQueryClient();
  const showDialog = (open: boolean) => {
    setDialogOpen(open);
    if (!open) setEditingAccount(undefined);
  };
  const keep = useKeepTyped(dialogOpen, showDialog, "Discard your changes to this account?");

  // The form fills in what it is given once and saves all of it, so it starts
  // from the account as it is now, not from what the list was read with.
  const edit = async (listed: AccountResponse) => {
    const now = await queryClient
      .fetchQuery({
        queryKey: accountKeys.detail(listed.id),
        queryFn: () => api.accounts.get(listed.id),
        staleTime: 0,
        retry: false,
      })
      .catch(() => listed);
    setEditingAccount(now);
    setDialogOpen(true);
  };

  if (isLoading) {
    return (
      <div className="flex flex-col gap-4">
        <Skeleton className="h-8 w-48" />
        {Array.from({ length: 3 }).map((_, i) => (
          <Skeleton key={i} className="h-48 w-full" />
        ))}
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-6">
      <CategoryHeader
        title="Accounts"
        actions={
          <>
          <Link href="/settings/accounts/add" prefetch={false} className={buttonVariants()}>
            <Plus className="mr-1 h-4 w-4" />
            Add Account
          </Link>
          <Dialog
            open={dialogOpen}
            onOpenChange={keep.requestOpenChange}
          >
            <DialogContent size="lg" onInput={keep.onInput}>
              <DialogHeader>
                <DialogTitle>
                  {editingAccount ? "Edit Account" : "Add Account"}
                </DialogTitle>
              </DialogHeader>
              <AccountForm
                account={editingAccount}
                onClose={() => showDialog(false)}
                onCancel={() => keep.requestOpenChange(false)}
              />
              {keep.dialog}
            </DialogContent>
          </Dialog>
          </>
        }
      />

      {accounts?.length === 0 && (
        <div className="flex flex-col items-center gap-3 py-12 text-muted-foreground">
          <Server className="h-12 w-12 opacity-50" />
          <p>No accounts configured</p>
          <p className="text-sm">Add an email account to get started</p>
        </div>
      )}

      <div className="flex flex-col gap-4">
        {accounts?.map((account) => (
          <AccountCard
            key={account.id}
            account={account}
            onEdit={(a) => void edit(a)}
          />
        ))}
      </div>

      <DavAccountsSection />
    </div>
  );
}

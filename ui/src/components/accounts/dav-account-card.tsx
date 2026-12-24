"use client";

/** CalDAV/CardDAV account under "Calendar and contact servers" -- the DAV
 * analogue of AccountCard, using the same never-connected vs retrying split
 * mail accounts use, since PostIMAP's `state`/`state_error` and this
 * backend's DAV sync state carry the same shape. */

import { useRef, useState } from "react";
import { Collapsible } from "@base-ui/react/collapsible";
import {
  AlertCircle,
  CheckCircle2,
  ChevronDown,
  KeyRound,
  Loader2,
  MoreVertical,
  Plus,
  RefreshCw,
  Server,
  Trash2,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import Link from "next/link";
import { Button, buttonVariants } from "@/components/ui/button";
import { FixWithAssistantButton } from "@/components/assistant/fix-account-button";
import { Card, CardContent } from "@/components/ui/card";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import {
  useCreateDavAccount,
  useDavAccounts,
  useDeleteDavAccount,
  useTriggerDavSync,
  useUpdateDavAccount,
} from "@/hooks/use-dav-accounts";
import { useToast } from "@/hooks/use-toast";
import { davCardStatus } from "@/lib/dav-account-status";
import { formatRelativeAgo } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { DavAccountResponse } from "@/types/api";

export function DavAccountForm({ onClose }: { onClose: () => void }) {
  const createDavAccount = useCreateDavAccount();

  return (
    <form
      className="flex flex-col gap-3"
      onSubmit={(e) => {
        e.preventDefault();
        const form = new FormData(e.currentTarget);
        createDavAccount.mutate(
          {
            name: form.get("name") as string,
            discovery_url: form.get("discovery_url") as string,
            username: form.get("username") as string,
            password: form.get("password") as string,
          },
          { onSuccess: onClose },
        );
      }}
    >
      <div className="grid gap-1.5">
        <Label htmlFor="dav-name">Name</Label>
        <Input id="dav-name" name="name" required placeholder="Nextcloud" />
      </div>
      <div className="grid gap-1.5">
        <Label htmlFor="dav-url">Server URL</Label>
        <Input id="dav-url" name="discovery_url" required placeholder="https://cloud.example.com" />
      </div>
      <div className="grid grid-cols-2 gap-3">
        <div className="grid gap-1.5">
          <Label htmlFor="dav-user">Username</Label>
          <Input id="dav-user" name="username" required />
        </div>
        <div className="grid gap-1.5">
          <Label htmlFor="dav-password">App password</Label>
          <Input id="dav-password" name="password" type="password" required />
        </div>
      </div>
      <p className="text-xs text-muted-foreground">
        Use an app-specific password where the server supports one, rather than the account
        password itself.
      </p>
      <div className="flex justify-end gap-2">
        <Button type="button" variant="outline" onClick={onClose}>
          Cancel
        </Button>
        <Button type="submit" disabled={createDavAccount.isPending}>
          {createDavAccount.isPending && <Loader2 className="mr-1 h-4 w-4 animate-spin" />}
          Add
        </Button>
      </div>
    </form>
  );
}

/** The new password alone, sent as the account's only change. The typed
 * text stays in the field until the server has taken it. */
function ChangePasswordForm({ account, onClose }: { account: DavAccountResponse; onClose: () => void }) {
  const updateDavAccount = useUpdateDavAccount();
  const { push } = useToast();
  const [password, setPassword] = useState("");
  const [failure, setFailure] = useState<string | null>(null);
  const busyRef = useRef(false);
  const fieldId = `dav-password-${account.id}`;

  return (
    <form
      className="flex flex-col gap-2"
      onSubmit={(e) => {
        e.preventDefault();
        if (busyRef.current || !password) return;
        busyRef.current = true;
        setFailure(null);
        updateDavAccount.mutate(
          { id: account.id, data: { password } },
          {
            onSuccess: () => {
              push(`Password saved. Signing in to ${account.name} again.`, "success");
              onClose();
            },
            onError: (err) => setFailure(`Not saved: ${err.message}`),
            onSettled: () => {
              busyRef.current = false;
            },
          },
        );
      }}
      onKeyDown={(e) => {
        if (e.key === "Escape") {
          e.stopPropagation();
          onClose();
        }
      }}
    >
      <Label htmlFor={fieldId} className="text-sm">
        New app password for {account.username}
      </Label>
      <div className="flex flex-wrap items-center gap-2">
        <Input
          id={fieldId}
          type="password"
          autoComplete="new-password"
          autoFocus
          value={password}
          onChange={(e) => setPassword(e.target.value)}
          className="h-8 min-w-0 flex-1 basis-48"
        />
        <div className="flex gap-2">
          <Button type="button" size="sm" variant="outline" onClick={onClose}>
            Cancel
          </Button>
          <Button type="submit" size="sm" disabled={!password || updateDavAccount.isPending}>
            {updateDavAccount.isPending && <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" />}
            Save
          </Button>
        </div>
      </div>
      {failure && <p className="text-xs text-destructive">{failure}</p>}
    </form>
  );
}

function DavAccountCard({ account }: { account: DavAccountResponse }) {
  const updateDavAccount = useUpdateDavAccount();
  const deleteDavAccount = useDeleteDavAccount();
  const triggerSync = useTriggerDavSync();
  const { push } = useToast();
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [changingPassword, setChangingPassword] = useState(false);

  const status = davCardStatus(account);
  const syncNow = () =>
    triggerSync.mutate(account.id, {
      onError: (err) => push(`Sync was not started: ${err.message}`, "error"),
    });

  const lastSyncedLabel = account.last_polled_at
    ? `Synced ${formatRelativeAgo(account.last_polled_at)}`
    : "Never synced";

  return (
    <Card size="sm" className="overflow-hidden">
      <Collapsible.Root open={expanded} onOpenChange={setExpanded}>
        <div className="flex items-center gap-2 px-4">
          <Collapsible.Trigger
            className="group/dav-trigger flex min-w-0 flex-1 items-center gap-2 rounded-md py-2.5 text-left"
            aria-label={expanded ? `Collapse ${account.name}` : `Expand ${account.name}`}
          >
            <span className="truncate text-sm font-medium">{account.name}</span>
            <Badge variant={status.badge.variant} className="ml-auto shrink-0">
              {status.badge.label}
            </Badge>
            <span className="hidden shrink-0 text-xs text-muted-foreground sm:inline">
              {lastSyncedLabel}
            </span>
            <ChevronDown className="h-4 w-4 shrink-0 text-muted-foreground transition-transform duration-200 group-data-[panel-open]/dav-trigger:rotate-180" />
          </Collapsible.Trigger>
          <DropdownMenu>
            <DropdownMenuTrigger
              render={<Button variant="ghost" size="icon-sm" />}
              aria-label={`${account.name} options`}
            >
              <MoreVertical className="h-4 w-4" />
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end">
              <DropdownMenuItem onClick={syncNow} disabled={triggerSync.isPending}>
                <RefreshCw className="mr-2 h-3.5 w-3.5" />
                Sync now
              </DropdownMenuItem>
              <DropdownMenuItem onClick={() => setChangingPassword(true)}>
                <KeyRound className="mr-2 h-3.5 w-3.5" />
                Change password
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

        {/* Outside the collapsible panel: what is wrong, and what fixes it,
            shows on the folded card, and a half-typed password survives
            folding it. */}
        {(status.sentence || changingPassword) && (
          <div className="flex flex-col gap-2 border-t px-4 py-3">
            {status.sentence && (
              <div
                title={account.state_error ?? undefined}
                className={cn(
                  "flex items-start gap-1.5 text-sm",
                  status.tone === "quiet" ? "text-muted-foreground" : "text-destructive",
                )}
              >
                <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                <span>{status.sentence}</span>
              </div>
            )}
            {status.hint && <p className="text-xs text-muted-foreground">{status.hint}</p>}
            {changingPassword ? (
              <ChangePasswordForm account={account} onClose={() => setChangingPassword(false)} />
            ) : (
              <div className="flex flex-wrap gap-2">
                {status.action === "change_password" && (
                  <Button size="sm" variant="outline" onClick={() => setChangingPassword(true)}>
                    <KeyRound className="mr-1 h-3.5 w-3.5" />
                    Change password
                  </Button>
                )}
                {status.action === "sync_now" && (
                  <Button size="sm" variant="outline" onClick={syncNow} disabled={triggerSync.isPending}>
                    <RefreshCw className={cn("mr-1 h-3.5 w-3.5", triggerSync.isPending && "animate-spin")} />
                    Sync now
                  </Button>
                )}
                {account.state === "error" && status.tone === "error" && (
                  <FixWithAssistantButton account={{ kind: "dav", id: account.id, name: account.name }} />
                )}
              </div>
            )}
          </div>
        )}

        <Collapsible.Panel className="overflow-hidden">
          <CardContent className="flex flex-col gap-3 border-t pt-3">
            <div className="flex items-center justify-between">
              <Label className="text-sm">Sync enabled</Label>
              <Switch
                checked={account.is_active}
                onCheckedChange={(checked: boolean) =>
                  updateDavAccount.mutate({ id: account.id, data: { is_active: checked } })
                }
              />
            </div>

            <div className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-sm">
              <div className="text-muted-foreground">Server</div>
              <div className="truncate">{account.discovery_url}</div>
              <div className="text-muted-foreground">User</div>
              <div className="truncate">{account.username}</div>
              <div className="text-muted-foreground sm:hidden">Synced</div>
              <div className="truncate sm:hidden">
                {account.last_polled_at ? formatRelativeAgo(account.last_polled_at) : "Never"}
              </div>
            </div>
            {account.collections.length > 0 && (
              <div className="flex flex-col gap-1 rounded-md border p-2 text-xs">
                {account.collections.map((c) => (
                  <div key={c.id} className="flex items-center justify-between">
                    <span className="flex items-center gap-1">
                      {c.initial_sync_done ? (
                        <CheckCircle2 className="h-3 w-3 text-green-500" />
                      ) : (
                        <Loader2 className="h-3 w-3 animate-spin text-muted-foreground" />
                      )}
                      {c.display_name ?? c.kind}
                    </span>
                    <span className="text-muted-foreground">
                      {c.initial_sync_done
                        ? `${c.total_count} items`
                        : c.backfill_total
                          ? `${c.total_count}/${c.backfill_total}`
                          : "syncing…"}
                    </span>
                  </div>
                ))}
              </div>
            )}
          </CardContent>
        </Collapsible.Panel>
      </Collapsible.Root>

      <ConfirmDialog
        open={confirmDelete}
        onOpenChange={setConfirmDelete}
        title={`Delete "${account.name}"?`}
        description="This removes the server and its mirrored calendars and contacts. It cannot be undone."
        isConfirming={deleteDavAccount.isPending}
        onConfirm={() =>
          deleteDavAccount.mutate(account.id, { onSuccess: () => setConfirmDelete(false) })
        }
      />
    </Card>
  );
}

export function DavAccountsSection() {
  const { data: davAccounts, isLoading } = useDavAccounts();
  return (
    <div className="flex flex-col gap-4">
      <div className="flex items-center justify-between">
        <h2 className="text-lg font-semibold">Calendar and contact servers</h2>
        <Link
          href="/settings/accounts/add?kind=dav"
          prefetch={false}
          className={buttonVariants({ variant: "outline" })}
        >
          <Plus className="mr-1 h-4 w-4" />
          Add server
        </Link>
      </div>

      {isLoading && <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" />}

      {!isLoading && (davAccounts ?? []).length === 0 && (
        <div className="flex flex-col items-center gap-2 py-8 text-muted-foreground">
          <Server className="h-10 w-10 opacity-50" />
          <p className="text-sm">No calendar or contact servers configured</p>
        </div>
      )}

      <div className="flex flex-col gap-4">
        {davAccounts?.map((account) => (
          <DavAccountCard key={account.id} account={account} />
        ))}
      </div>
    </div>
  );
}

export { DavAccountCard };

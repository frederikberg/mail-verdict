"use client";

/**
 * Admin > Users: who is on this instance, their role, how their accounts are
 * doing, and their sign-ins and sign-in subjects. What an account is called
 * and what is inside it stay with the person.
 */

import { useMemo, useState } from "react";
import { ChevronDown, CircleAlert, MoreVertical, UserPlus } from "lucide-react";

import { AdminAssistantUsage } from "@/components/settings/admin-assistant";
import { CategoryHeader } from "@/components/settings/blocks";
import { OptionSelect } from "@/components/settings/setting-fields";
import { SignInList } from "@/components/settings/sign-in-list";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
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
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import {
  useAdminAccounts,
  useAdminUnlock,
  useAdminUsers,
  useCreateAdminUser,
  useRemoveAdminUser,
  useUpdateAdminUser,
} from "@/hooks/use-admin";
import { useMe } from "@/hooks/use-me";
import {
  useAddSubject,
  useAdminSignIns,
  useRemoveSubject,
  useRevokeSignIn,
  useSignOutUser,
} from "@/hooks/use-sign-ins";
import { useToast } from "@/hooks/use-toast";
import { ApiError } from "@/lib/api";
import { formatRelativeAgo, formatRelativeDate } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { AdminAccountState, AdminUnlockState, AdminUser } from "@/types/api";

function errorText(err: unknown, fallback: string): string {
  return err instanceof ApiError ? err.message : fallback;
}

function StateDot({ state }: { state: string }) {
  const bad = state === "error";
  return (
    <span
      role="img"
      aria-label={bad ? "Has an error" : state}
      className={cn("inline-block h-2 w-2 shrink-0 rounded-full", bad ? "bg-destructive" : "bg-emerald-500")}
    />
  );
}

const ERROR_WORDS: Record<string, string> = {
  sign_in_refused: "Sign-in refused",
  host_unreachable: "Server unreachable",
  tls_failed: "No secure connection",
  timeout: "Server does not answer",
};

/** How an account is doing, in words. */
function stateWords(account: AdminAccountState): string {
  if (!account.is_active) return "Off";
  if (account.state === "error") return ERROR_WORDS[account.error_class ?? ""] ?? "Has an error";
  if (account.state === "locked") return "Waiting to be unlocked";
  return account.state === "active" ? "Working" : "Syncing";
}

// --- Dialogs ------------------------------------------------------------

function PreCreateDialog({ open, onOpenChange }: { open: boolean; onOpenChange: (o: boolean) => void }) {
  const create = useCreateAdminUser();
  const [subject, setSubject] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [email, setEmail] = useState("");
  const [role, setRole] = useState<"user" | "admin">("user");
  const [error, setError] = useState<string | null>(null);

  const reset = () => {
    setSubject("");
    setDisplayName("");
    setEmail("");
    setRole("user");
    setError(null);
  };

  const submit = () => {
    if (create.isPending) return;
    if (!subject.trim() || !displayName.trim()) {
      setError("A sign-in subject and a name are required.");
      return;
    }
    create.mutate(
      {
        subject: subject.trim(),
        display_name: displayName.trim(),
        email: email.trim() || null,
        role,
      },
      {
        onSuccess: () => {
          reset();
          onOpenChange(false);
        },
        onError: (err) => setError(errorText(err, "Could not add the user")),
      },
    );
  };

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (!next) reset();
        onOpenChange(next);
      }}
    >
      <DialogContent size="md">
        <DialogHeader>
          <DialogTitle>Pre-create a user</DialogTitle>
        </DialogHeader>
        <p className="text-sm text-muted-foreground">
          For someone who has not signed in yet, such as a test user. Everyone else appears here on
          their first sign-in.
        </p>
        <div className="grid gap-3">
          <div className="grid gap-1.5">
            <Label htmlFor="new-user-subject">Sign-in subject</Label>
            <Input
              id="new-user-subject"
              value={subject}
              placeholder="The sub claim their sign-in carries"
              onChange={(e) => setSubject(e.target.value)}
            />
          </div>
          <div className="grid gap-1.5">
            <Label htmlFor="new-user-name">Name</Label>
            <Input
              id="new-user-name"
              value={displayName}
              onChange={(e) => setDisplayName(e.target.value)}
            />
          </div>
          <div className="grid gap-1.5">
            <Label htmlFor="new-user-email">Email (optional)</Label>
            <Input id="new-user-email" type="email" value={email} onChange={(e) => setEmail(e.target.value)} />
          </div>
          <div className="grid gap-1.5">
            <Label>Role</Label>
            <OptionSelect
              aria-label="Role"
              value={role}
              options={[
                { value: "user", label: "User" },
                { value: "admin", label: "Admin" },
              ]}
              className="w-40"
              onChange={(v) => setRole(v as "user" | "admin")}
            />
          </div>
        </div>
        {error && (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}
        <div className="flex justify-end gap-2">
          <Button variant="outline" onClick={() => onOpenChange(false)}>
            Cancel
          </Button>
          <Button disabled={create.isPending} onClick={submit}>
            Add user
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}

function RenameDialog({ user, onClose }: { user: AdminUser; onClose: () => void }) {
  const update = useUpdateAdminUser();
  const [name, setName] = useState(user.display_name);
  const [error, setError] = useState<string | null>(null);
  const submit = () => {
    if (!name.trim() || update.isPending) return;
    update.mutate(
      { id: user.id, data: { display_name: name.trim() } },
      { onSuccess: onClose, onError: (err) => setError(errorText(err, "Could not rename")) },
    );
  };
  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent size="sm">
        <DialogHeader>
          <DialogTitle>Rename user</DialogTitle>
        </DialogHeader>
        <div className="grid gap-1.5">
          <Label htmlFor="rename-user">Name</Label>
          <Input
            id="rename-user"
            value={name}
            onChange={(e) => setName(e.target.value)}
            onKeyDown={(e) => e.key === "Enter" && submit()}
          />
        </div>
        {error && <p className="text-sm text-destructive">{error}</p>}
        <div className="flex justify-end gap-2">
          <Button variant="outline" onClick={onClose}>
            Cancel
          </Button>
          <Button disabled={!name.trim() || update.isPending} onClick={submit}>
            Save
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}

function AddSubjectDialog({ user, onClose }: { user: AdminUser; onClose: () => void }) {
  const add = useAddSubject();
  const [subject, setSubject] = useState("");
  const [error, setError] = useState<string | null>(null);
  const submit = () => {
    if (!subject.trim() || add.isPending) return;
    add.mutate(
      { userId: user.id, subject: subject.trim(), access: "full" },
      { onSuccess: onClose, onError: (err) => setError(errorText(err, "Could not add it")) },
    );
  };
  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent size="md">
        <DialogHeader>
          <DialogTitle>Add a sign-in subject</DialogTitle>
        </DialogHeader>
        <p className="text-sm text-muted-foreground">
          Another login that signs in as {user.display_name}, with everything they may do: the sub
          claim its tokens carry. A machine user with limited access is attached under Access keys.
        </p>
        <div className="grid gap-1.5">
          <Label htmlFor="add-subject">Subject</Label>
          <Input
            id="add-subject"
            value={subject}
            onChange={(e) => setSubject(e.target.value)}
            onKeyDown={(e) => e.key === "Enter" && submit()}
          />
        </div>
        {error && (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}
        <div className="flex justify-end gap-2">
          <Button variant="outline" onClick={onClose}>
            Cancel
          </Button>
          <Button disabled={!subject.trim() || add.isPending} onClick={submit}>
            Add
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}

/** One person's sign-ins and the subjects they sign in under, loaded when
 * their row is opened. */
function UserAccess({ user }: { user: AdminUser }) {
  const { push } = useToast();
  const { data: signIns } = useAdminSignIns({ userId: user.id });
  const revoke = useRevokeSignIn();
  const remove = useRemoveSubject();
  const [removing, setRemoving] = useState<string | null>(null);

  return (
    <div className="flex flex-col gap-3 py-2">
      <div className="flex flex-col gap-1.5">
        <h3 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
          Sign-ins
        </h3>
        {signIns ? (
          <SignInList
            signIns={signIns}
            isRevoking={revoke.isPending}
            empty="Nothing has signed in yet."
            onRevoke={(signIn) =>
              revoke.mutateAsync(signIn.id).catch((err: unknown) =>
                push(errorText(err, "Could not sign it out"), "error"),
              )
            }
          />
        ) : (
          <Skeleton className="h-10 w-full" />
        )}
      </div>
      <div className="flex flex-col gap-1">
        <h3 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
          Sign-in subjects
        </h3>
        {user.subjects.length === 0 && (
          <p className="text-xs text-muted-foreground">None: nobody signs in as this user.</p>
        )}
        {user.subjects.map((subject) => (
          <div key={subject} className="flex items-center gap-2 text-sm">
            <span className="min-w-0 flex-1 break-all font-mono text-xs">{subject}</span>
            <Button variant="ghost" size="sm" onClick={() => setRemoving(subject)}>
              Remove
            </Button>
          </div>
        ))}
      </div>
      <ConfirmDialog
        open={removing !== null}
        onOpenChange={(open) => !open && setRemoving(null)}
        title="Remove this subject?"
        description={`Tokens with this subject no longer sign in as ${user.display_name}, and the phones and access keys that used it are signed out.`}
        confirmLabel="Remove"
        isConfirming={remove.isPending}
        onConfirm={() => {
          if (removing === null) return;
          remove.mutate(
            { userId: user.id, subject: removing },
            {
              onSettled: () => setRemoving(null),
              onError: (err) => push(errorText(err, "Could not remove it"), "error"),
            },
          );
        }}
      />
    </div>
  );
}

// --- Rows ---------------------------------------------------------------

/** How safe their mailbox is: how many ways in they have, and whether the
 * server still holds one. Amber with what to do about it while that is short. */
function Safety({ state, isSelf }: { state: AdminUnlockState; isSelf: boolean }) {
  if (state.person === "new") return <span>Not set up yet: no Mail Key</span>;
  if (state.person === "set_up" && state.ways_in >= 2) return <span>{state.ways_in} ways in</span>;
  const words =
    state.person === "custody"
      ? "The server still holds a key to their mail, so whoever runs it could read it. " +
        "That ends once they have two ways in of their own: two devices, or a device and " +
        "their Mail Key tried under Security."
      : (state.ways_in === 1 ? "Only one way in. " : "No way in that is sure to work. ") +
        (isSelf
          ? "Try your Mail Key under Security, or set up a second device."
          : "Ask them to try their Mail Key under Security, or to set up a second device.");
  return (
    <span className="flex items-start gap-1.5 text-foreground">
      <CircleAlert className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-600 dark:text-amber-400" />
      {words}
    </span>
  );
}

function AccountLine({ account }: { account: AdminAccountState }) {
  return (
    <div className="flex items-center gap-2 py-1.5">
      <StateDot state={account.state} />
      <span className="min-w-0 flex-1 break-words text-sm">
        {account.kind === "dav" ? "Calendar and contacts account" : "Mail account"}
        <span className="ml-1.5 text-xs text-muted-foreground">{stateWords(account)}</span>
      </span>
    </div>
  );
}

type Pending =
  | { kind: "role"; user: AdminUser }
  | { kind: "disable"; user: AdminUser }
  | { kind: "sign-out"; user: AdminUser }
  | { kind: "remove"; user: AdminUser }
  /** Asked again: archived mail of theirs exists only here. */
  | { kind: "remove-archive"; user: AdminUser };

function UserRow({
  user,
  accounts,
  safety,
  waiting,
  setAside,
  isSelf,
  onRename,
  onPending,
  onEnable,
  onAddSubject,
}: {
  user: AdminUser;
  accounts: AdminAccountState[];
  safety?: AdminUnlockState;
  /** Their mail waits for one of their devices to unlock it. */
  waiting: boolean;
  /** Mailboxes they set aside when they started over. */
  setAside: AdminUser[];
  isSelf: boolean;
  onRename: () => void;
  onPending: (p: Pending) => void;
  onEnable: () => void;
  onAddSubject: () => void;
}) {
  const [open, setOpen] = useState(false);
  const isAdmin = user.role === "admin";
  const locked = isSelf || user.is_owner;
  return (
    <div data-testid="user-row" className="border-b last:border-b-0">
      <div className="flex items-start gap-2 px-3 py-3">
        <button
          type="button"
          aria-expanded={open}
          aria-label={`${open ? "Hide" : "Show"} accounts and sign-ins of ${user.display_name}`}
          className="mt-0.5 rounded p-0.5 text-muted-foreground hover:text-foreground"
          onClick={() => setOpen((v) => !v)}
        >
          <ChevronDown className={cn("h-4 w-4 transition-transform", !open && "-rotate-90")} />
        </button>
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
            <span className="break-words text-sm font-medium">{user.display_name}</span>
            {isSelf && <Badge variant="outline">you</Badge>}
            <Badge variant={isAdmin ? "default" : "secondary"}>{isAdmin ? "Admin" : "User"}</Badge>
            {user.disabled && <Badge variant="destructive">sign-in disabled</Badge>}
            {user.is_owner && <Badge variant="outline">instance owner</Badge>}
            {!user.last_seen_at && !locked && <Badge variant="outline">not signed in yet</Badge>}
          </div>
          <div className="mt-1 flex flex-col gap-0.5 text-xs text-muted-foreground">
            {(user.email || !user.is_owner) && (
              <span className="break-all">{user.email ?? "machine user"}</span>
            )}
            {safety && <Safety state={safety} isSelf={isSelf} />}
            {waiting && <span>Waiting for one of their devices</span>}
            {setAside.map((mailbox) => (
              <span key={mailbox.id}>
                Earlier mailbox, set aside {formatRelativeDate(mailbox.parked_at)}
              </span>
            ))}
            <span className="inline-flex items-center gap-1.5">
              {accounts.some((a) => a.state === "error") && <StateDot state="error" />}
              {user.account_count} mail · {user.dav_account_count} calendar · last seen{" "}
              {isSelf ? "now" : user.last_seen_at ? formatRelativeAgo(user.last_seen_at) : "never"}
            </span>
          </div>
        </div>
        <DropdownMenu>
          <DropdownMenuTrigger
            render={
              <Button variant="ghost" size="icon" className="h-8 w-8" aria-label={`Actions for ${user.display_name}`} />
            }
          >
            <MoreVertical className="h-4 w-4" />
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end" className="min-w-48">
            {!locked && (
              <DropdownMenuItem onClick={() => onPending({ kind: "role", user })}>
                {isAdmin ? "Remove admin" : "Make admin"}
              </DropdownMenuItem>
            )}
            <DropdownMenuItem onClick={onRename}>Rename…</DropdownMenuItem>
            <DropdownMenuItem onClick={onAddSubject}>Add a sign-in subject…</DropdownMenuItem>
            {!isSelf && (
              <DropdownMenuItem variant="destructive" onClick={() => onPending({ kind: "sign-out", user })}>
                Sign out everywhere…
              </DropdownMenuItem>
            )}
            {!locked && (
              <>
                <DropdownMenuSeparator />
                {user.disabled ? (
                  <DropdownMenuItem onClick={onEnable}>Enable sign-in</DropdownMenuItem>
                ) : (
                  <DropdownMenuItem variant="destructive" onClick={() => onPending({ kind: "disable", user })}>
                    Disable sign-in
                  </DropdownMenuItem>
                )}
                <DropdownMenuItem variant="destructive" onClick={() => onPending({ kind: "remove", user })}>
                  Remove user…
                </DropdownMenuItem>
              </>
            )}
          </DropdownMenuContent>
        </DropdownMenu>
      </div>
      {open && (
        <div className="border-t bg-muted/20 px-4 py-2 pl-10">
          {accounts.length === 0 && <p className="py-1 text-xs text-muted-foreground">No accounts.</p>}
          {accounts.map((a) => (
            <AccountLine key={a.id} account={a} />
          ))}
          <UserAccess user={user} />
        </div>
      )}
    </div>
  );
}

export function AdminUsers() {
  const me = useMe();
  const { push } = useToast();
  const { data: users, isLoading, error } = useAdminUsers();
  const { data: owners } = useAdminAccounts();
  const { data: unlock } = useAdminUnlock();
  // A mailbox set aside belongs to its person and is nobody of its own.
  const people = users?.filter((user) => user.parked_for === null);
  const update = useUpdateAdminUser();
  const signOut = useSignOutUser();
  const remove = useRemoveAdminUser();

  const [createOpen, setCreateOpen] = useState(false);
  const [renaming, setRenaming] = useState<AdminUser | null>(null);
  const [addingSubject, setAddingSubject] = useState<AdminUser | null>(null);
  const [pending, setPending] = useState<Pending | null>(null);

  const byUser = useMemo(() => new Map((owners ?? []).map((p) => [p.user_id, p])), [owners]);
  const unowned = byUser.get(null)?.accounts ?? [];

  const mutate = (user: AdminUser, data: { role?: "admin" | "user"; disabled?: boolean }, done: () => void) =>
    update.mutate(
      { id: user.id, data },
      {
        onSuccess: done,
        onError: (err) => {
          done();
          push(errorText(err, "Could not save the change"), "error");
        },
      },
    );

  return (
    <div className="flex flex-col gap-4">
      <CategoryHeader
        title="Users"
        description="Sign-in is through your identity provider; a person appears here after their first sign-in. You manage who exists and how they sign in. What someone's accounts are called and what is in them stays locked with their own key."
        actions={
          <Button size="sm" onClick={() => setCreateOpen(true)}>
            <UserPlus className="mr-1 h-3.5 w-3.5" />
            Pre-create user…
          </Button>
        }
      />

      {isLoading && (
        <div className="flex flex-col gap-2">
          {[0, 1, 2].map((i) => (
            <Skeleton key={i} className="h-16 w-full" />
          ))}
        </div>
      )}
      {error && !users && (
        <p role="alert" className="text-sm text-destructive">
          {errorText(error, "Could not load the users.")}
        </p>
      )}
      {people && people.length <= 1 && (
        <p className="text-sm text-muted-foreground">Only you so far.</p>
      )}
      {users && (
        <div className="overflow-hidden rounded-xl bg-card ring-1 ring-foreground/10">
          {people?.map((user) => (
            <UserRow
              key={user.id}
              user={user}
              isSelf={user.id === me.user_id}
              accounts={byUser.get(user.id)?.accounts ?? []}
              safety={unlock?.find((s) => s.user_id === user.id)}
              setAside={(users ?? []).filter((u) => u.parked_for === user.id)}
              waiting={byUser.get(user.id)?.locked ?? false}
              onRename={() => setRenaming(user)}
              onPending={setPending}
              onEnable={() => mutate(user, { disabled: false }, () => undefined)}
              onAddSubject={() => setAddingSubject(user)}
            />
          ))}
        </div>
      )}

      <AdminAssistantUsage />

      {unowned.length > 0 && (
        <div className="rounded-xl bg-card px-4 py-3 ring-1 ring-foreground/10">
          <h2 className="text-sm font-medium">Unowned accounts</h2>
          <p className="mb-1 text-xs text-muted-foreground">
            Nobody can use these, and MailVerdict cannot assign or remove them. Delete their rows
            from the database, then add each account again under Settings &gt; Accounts.
          </p>
          {unowned.map((a) => (
            <div key={a.id}>
              <AccountLine account={a} />
              <p className="break-all pl-4 font-mono text-xs text-muted-foreground">
                {a.kind === "dav" ? "dav_accounts" : "accounts"} {a.id}
              </p>
            </div>
          ))}
        </div>
      )}

      <PreCreateDialog open={createOpen} onOpenChange={setCreateOpen} />
      {renaming && <RenameDialog user={renaming} onClose={() => setRenaming(null)} />}
      {addingSubject && (
        <AddSubjectDialog user={addingSubject} onClose={() => setAddingSubject(null)} />
      )}
      {pending?.kind === "role" && (
        <ConfirmDialog
          open
          onOpenChange={(open) => !open && setPending(null)}
          title={
            pending.user.role === "admin"
              ? `Remove admin from ${pending.user.display_name}?`
              : `Make ${pending.user.display_name} an admin?`
          }
          description={
            pending.user.role === "admin"
              ? "They keep their own mail and rules but lose access to Administration."
              : "They gain access to Administration: models, provider keys, queues, and how other people's accounts are doing."
          }
          confirmLabel={pending.user.role === "admin" ? "Remove admin" : "Make admin"}
          confirmVariant="default"
          isConfirming={update.isPending}
          onConfirm={() =>
            mutate(pending.user, { role: pending.user.role === "admin" ? "user" : "admin" }, () =>
              setPending(null),
            )
          }
        />
      )}
      {pending?.kind === "disable" && (
        <ConfirmDialog
          open
          onOpenChange={(open) => !open && setPending(null)}
          title={`Disable sign-in for ${pending.user.display_name}?`}
          description="They can no longer use MailVerdict until you enable them again. Their accounts and rules stay as they are."
          confirmLabel="Disable sign-in"
          isConfirming={update.isPending}
          onConfirm={() => mutate(pending.user, { disabled: true }, () => setPending(null))}
        />
      )}
      {(pending?.kind === "remove" || pending?.kind === "remove-archive") && (
        <ConfirmDialog
          open
          onOpenChange={(open) => !open && setPending(null)}
          title={
            pending.kind === "remove"
              ? `Remove ${pending.user.display_name} completely?`
              : "Remove their archived mail too?"
          }
          description={
            pending.kind === "remove-archive"
              ? "Some of their mail was moved out of their mailbox into the archive and exists only here. Removing them deletes it for good. They can move it back to their mailbox themselves first."
              : "Their mail, calendar and contact accounts are deleted from MailVerdict along with their orders, rules, views, settings, alerts, sign-ins, the keys to all of it, and any mailbox they set aside. Nothing changes on their mail or calendar servers, and none of it can be brought back. To keep someone out without deleting anything, disable their sign-in instead."
          }
          confirmLabel={pending.kind === "remove" ? "Remove user" : "Remove user and archive"}
          isConfirming={remove.isPending}
          onConfirm={() =>
            remove.mutate(
              { id: pending.user.id, withArchive: pending.kind === "remove-archive" },
              {
                onSuccess: () => {
                  push(`${pending.user.display_name} was removed`, "success");
                  setPending(null);
                },
                onError: (err) => {
                  if (err instanceof ApiError && err.status === 409 && pending.kind === "remove") {
                    setPending({ kind: "remove-archive", user: pending.user });
                    return;
                  }
                  push(errorText(err, "Could not remove them"), "error");
                  setPending(null);
                },
              },
            )
          }
        />
      )}
      {pending?.kind === "sign-out" && (
        <ConfirmDialog
          open
          onOpenChange={(open) => !open && setPending(null)}
          title={`Sign ${pending.user.display_name} out everywhere?`}
          description="Every phone, web browser and access key of theirs is signed out. Phones and browsers can sign in again; their access keys stay refused."
          confirmLabel="Sign out everywhere"
          isConfirming={signOut.isPending}
          onConfirm={() =>
            signOut.mutate(pending.user.id, {
              onSuccess: ({ revoked }) =>
                push(`${revoked} sign-in${revoked === 1 ? "" : "s"} signed out`, "success"),
              onError: (err) => push(errorText(err, "Could not sign them out"), "error"),
              onSettled: () => setPending(null),
            })
          }
        />
      )}
    </div>
  );
}

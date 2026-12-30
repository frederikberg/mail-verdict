"use client";

import { useEffect, useRef, useState } from "react";
import { useAtom, useAtomValue } from "jotai";

import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectLabel,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  ADDRESS_LIST,
  ComposeForm,
  PutAsideButton,
  type ComposeFormControls,
} from "@/components/mail/compose-form";
import { DiscardChangesDialog } from "@/components/mail/discard-changes-dialog";
import { UnsentRows } from "@/components/mail/unsent-mails";
import { useAccounts } from "@/hooks/use-accounts";
import { useIdentities } from "@/hooks/use-identities";
import { useWaitingMails } from "@/hooks/use-unsent-mail";
import { composeIntentAtom, selectedAccountIdAtom, type ComposeIntent } from "@/lib/atoms";
import { unsentTitle } from "@/lib/unsent-mail";
import { cn } from "@/lib/utils";
import type { AccountResponse, Identity } from "@/types/api";

/** One selectable "From" address, grouped per account -- either a real
 * identity row, or, for an account that has never had one added, a stand-in
 * for the address it would actually send with (accounts.imap_user, the
 * same fallback resolve_send_from_addr uses server-side). Without the
 * stand-in, an account with no identity of its own would offer no way at
 * all to pick which account a fresh message sends from -- the one thing
 * the account picker this replaced did unconditionally. `identityId` is
 * only set for a real row: the stand-in must never be sent as
 * identity_id, since it names nothing that exists.
 */
interface PickableAddress {
  key: string;
  accountId: string;
  identityId: string | undefined;
  address: string;
  displayName: string | null;
  isDefault: boolean;
}

/** "Frederik Berg <frederik.berg@posteo.net>", or the bare address when
 * there's no display name -- what actually distinguishes several
 * identities sharing one display name is the address, so it is never
 * dropped from the label. */
function formatAddressLabel(entry: Pick<PickableAddress, "displayName" | "address">): string {
  return entry.displayName ? `${entry.displayName} <${entry.address}>` : entry.address;
}

function pickableAddresses(
  accounts: AccountResponse[], identities: Identity[],
): PickableAddress[] {
  return accounts.flatMap((account): PickableAddress[] => {
    const real = identities.filter((i) => i.account_id === account.id);
    if (real.length > 0) {
      return real.map((identity) => ({
        key: identity.id,
        accountId: account.id,
        identityId: identity.id,
        address: identity.address,
        displayName: identity.display_name,
        isDefault: identity.is_default,
      }));
    }
    return [
      {
        key: `account-default:${account.id}`,
        accountId: account.id,
        identityId: undefined,
        address: account.imap_user,
        displayName: null,
        isDefault: true,
      },
    ];
  });
}

function defaultAddressForAccount(
  addresses: PickableAddress[], accountId: string | undefined,
): PickableAddress | undefined {
  if (!accountId) return undefined;
  const forAccount = addresses.filter((a) => a.accountId === accountId);
  return forAccount.find((a) => a.isDefault) ?? forAccount[0];
}

/** A mail being written in the window: what it was asked for with, and a number
 * that makes each request a composer of its own. */
interface Writing {
  nonce: number;
  intent: ComposeIntent;
}

/**
 * The compose window. Opened from anywhere through `composeIntentAtom`; it is
 * mounted once in the application's layout, so it is there on every page and
 * whether or not the sidebar is.
 */
export function ComposeDialog() {
  const { data: accounts } = useAccounts();
  const { data: identities } = useIdentities();
  const currentAccountId = useAtomValue(selectedAccountIdAtom);
  const [intent, setIntent] = useAtom(composeIntentAtom);
  const [writing, setWriting] = useState<Writing | null>(null);
  const [open, setOpen] = useState(false);
  const [pickedKey, setPickedKey] = useState<string | undefined>(undefined);
  const [isDirty, setIsDirty] = useState(false);
  const [confirmClose, setConfirmClose] = useState(false);
  const [maximized, setMaximized] = useState(false);
  const controlsRef = useRef<ComposeFormControls | null>(null);
  const popupRef = useRef<HTMLDivElement>(null);
  const begunNew = useWaitingMails().filter((mail) => mail.origin === "new");

  const addresses = pickableAddresses(accounts ?? [], identities ?? []);
  const taken = writing?.intent.unsent;

  useEffect(() => {
    if (!intent) return;
    setIntent(null);
    setWriting((before) => ({ nonce: (before?.nonce ?? 0) + 1, intent }));
    setPickedKey(intent.unsent?.mail.identityId);
    setIsDirty(false);
    setConfirmClose(false);
    setOpen(true);
  }, [intent, setIntent]);

  // One From control spanning every account -- which account this message
  // sends from follows from which address is picked, rather than the
  // other way around (the account picker this replaced chose the account
  // first and left the address to ComposeForm's own, separate select).
  const effectiveAddress =
    addresses.find((a) => a.key === pickedKey) ??
    defaultAddressForAccount(addresses, taken?.mail.accountId) ??
    defaultAddressForAccount(
      addresses,
      currentAccountId && currentAccountId !== "unified" ? currentAccountId : undefined,
    ) ??
    defaultAddressForAccount(addresses, accounts?.[0]?.id) ??
    addresses[0];
  const effectiveAccountId = effectiveAddress?.accountId ?? accounts?.[0]?.id;

  const close = () => {
    setOpen(false);
    // A close asked for while a send was in flight raised the unsaved-work
    // prompt; the send completing is what closes the dialog now, and the
    // prompt goes with it rather than staying over the page with nothing
    // left to save.
    setConfirmClose(false);
    setIsDirty(false);
  };

  const putAside = () => {
    controlsRef.current?.putAside();
    close();
  };

  /** Where a new mail starts: its first field that is still empty. */
  const firstField = () =>
    popupRef.current?.querySelector<HTMLElement>(
      prefilled?.to?.length ? "input[placeholder=Subject]" : '[data-recipient-field="to"] input',
    );
  // The accounts may come in after the window opened, and the form with them.
  const isReady = open && !!effectiveAccountId;
  useEffect(() => {
    if (isReady && !taken && document.activeElement === popupRef.current) firstField()?.focus();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isReady]);

  const prefilled = writing && !writing.intent.unsent ? writing.intent : undefined;

  return (
    <Dialog
      open={open}
      onOpenChange={(next, eventDetails) => {
        // Escape, an outside click and the dialog's own close button all
        // reach here as the same request -- each of them asks when something
        // was written.
        if (next) return;
        if (isDirty) {
          eventDetails.cancel();
          setConfirmClose(true);
          return;
        }
        putAside();
      }}
    >
      <DialogContent
        ref={popupRef}
        size="lg"
        // Composing is not a blocking task -- the mailbox behind it should
        // stay legible while writing, not just dimmed.
        overlayBlur={false}
        // Never on a button: Enter would press it in the middle of a word. A mail
        // taken up again goes on in its text, which the editor focuses itself.
        initialFocus={() => (taken ? false : (firstField() ?? popupRef.current ?? false))}
        className={cn("max-h-(--app-vh,100dvh) grid-cols-[minmax(0,1fr)] overflow-y-auto", maximized && "flex flex-col")}
        // Inline rather than a class: the maximized size is viewport-relative and has
        // to override the size prop's own max-width, which no utility class can do
        // reliably across breakpoints.
        style={maximized ? { width: "95vw", height: "92vh", maxWidth: "none" } : undefined}
      >
        <PutAsideButton className="absolute top-2 right-10" onClick={putAside} />
        <DialogHeader>
          <DialogTitle className="pr-16">{taken ? unsentTitle(taken.mail) : "New Message"}</DialogTitle>
        </DialogHeader>
        {writing && !taken && !isDirty && begunNew.length > 0 && (
          <div className="rounded-md border">
            <UnsentRows mails={begunNew} />
          </div>
        )}
        {addresses.length > 1 && (
          <div className="grid grid-cols-[3rem_1fr] items-center gap-2">
            <span className="text-xs text-muted-foreground">From</span>
            <Select
              value={effectiveAddress?.key}
              onValueChange={(value) => setPickedKey(value ?? undefined)}
            >
              <SelectTrigger className="h-8 min-w-0">
                <SelectValue placeholder="From address">
                  {(v: string) => {
                    const found = addresses.find((a) => a.key === v);
                    return found ? formatAddressLabel(found) : "From address";
                  }}
                </SelectValue>
              </SelectTrigger>
              <SelectContent className={ADDRESS_LIST}>
                {(accounts ?? []).map((account) => {
                  const accountAddresses = addresses.filter((a) => a.accountId === account.id);
                  if (accountAddresses.length === 0) return null;
                  return (
                    <SelectGroup key={account.id}>
                      {accounts && accounts.length > 1 && (
                        <SelectLabel>{account.name}</SelectLabel>
                      )}
                      {accountAddresses.map((entry) => (
                        <SelectItem key={entry.key} value={entry.key}>
                          {formatAddressLabel(entry)}
                        </SelectItem>
                      ))}
                    </SelectGroup>
                  );
                })}
              </SelectContent>
            </Select>
          </div>
        )}
        {writing && effectiveAccountId && (
          <ComposeForm
            key={writing.nonce}
            accountId={effectiveAccountId}
            origin="new"
            unsent={taken}
            defaultIdentityId={effectiveAddress?.identityId}
            hideIdentityPicker
            defaultTo={prefilled?.to}
            defaultCc={prefilled?.cc}
            defaultBcc={prefilled?.bcc}
            defaultSubject={prefilled?.subject}
            defaultBodyHtml={prefilled?.bodyHtml}
            onDone={close}
            onDirtyChange={setIsDirty}
            onMaximizedChange={setMaximized}
            onControlsReady={(controls) => {
              controlsRef.current = controls;
            }}
          />
        )}
        {!effectiveAccountId && (
          <p className="text-sm text-muted-foreground">
            Add an account before composing a message.
          </p>
        )}
      </DialogContent>
      <DiscardChangesDialog
        open={confirmClose}
        onOpenChange={setConfirmClose}
        controls={controlsRef}
        onClose={close}
      />
    </Dialog>
  );
}

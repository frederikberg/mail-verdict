"use client";

import { useEffect, useState } from "react";
import { useAtomValue } from "jotai";
import { Mail, Undo2 } from "lucide-react";

import { Button } from "@/components/ui/button";
import { useCancelPendingSend, usePendingSends } from "@/hooks/use-outbox";
import { useAccounts } from "@/hooks/use-accounts";
import { useIdentities } from "@/hooks/use-identities";
import { useToast } from "@/hooks/use-toast";
import { fetchFiles, fromServer, useContinueUnsent } from "@/hooks/use-unsent-mail";
import { api } from "@/lib/api";
import { selectedAccountIdAtom, isUnifiedViewAtom } from "@/lib/atoms";
import { keepFiles, keepUnsent, removeUnsent } from "@/lib/unsent-mail";
import type { Identity, PendingSendResponse } from "@/types/api";

function secondsRemaining(sendAfter: string): number {
  return Math.max(0, Math.ceil((new Date(sendAfter).getTime() - Date.now()) / 1000));
}

function PendingSendRow({
  row,
  accountName,
  identities,
}: {
  row: PendingSendResponse;
  accountName: string | null;
  identities: Identity[] | undefined;
}) {
  const [remaining, setRemaining] = useState(() => secondsRemaining(row.send_after));
  const cancel = useCancelPendingSend();
  const { push: pushToast } = useToast();
  const continueUnsent = useContinueUnsent();

  useEffect(() => {
    const id = setInterval(() => setRemaining(secondsRemaining(row.send_after)), 250);
    return () => clearInterval(id);
  }, [row.send_after]);

  return (
    <div className="flex items-center gap-2 border-b bg-muted px-3 py-1.5 text-sm">
      <Mail className="h-4 w-4 shrink-0 text-muted-foreground" />
      <span>Sending in {remaining}s...</span>
      {accountName && (
        <span className="shrink-0 truncate rounded-full border px-1.5 py-0 text-[10px] text-muted-foreground">
          {accountName}
        </span>
      )}
      <Button
        variant="ghost"
        size="sm"
        className="ml-auto h-6 gap-1 px-2"
        disabled={cancel.isPending}
        onClick={() => {
          // Written down before the server lets go of it: from then on this
          // browser has the only copy that anybody is shown.
          const mail = fromServer(row, identities);
          keepUnsent(mail);
          cancel.mutate(row.id, {
            onSuccess: async () => {
              pushToast("Send cancelled", "success");
              keepFiles(mail.id, await fetchFiles(row, (id) => api.outbox.pendingAttachment(row.id, id)));
              await continueUnsent(mail);
            },
            onError: () => {
              removeUnsent(mail.id);
              pushToast("Too late — the message already sent", "warning");
            },
          });
        }}
      >
        <Undo2 className="h-3.5 w-3.5" />
        Undo
      </Button>
    </div>
  );
}

/** Persistent banner for a send still inside its undo window -- the
 * grace period settings.outbox.undo_send_seconds gives every send before
 * it becomes a real, irreversible outbox row. Not scoped tighter than the
 * current account/unified view, so a send from another account doesn't need its own view open to still
 * be cancellable. */
export function UndoSendBanner() {
  const accountId = useAtomValue(selectedAccountIdAtom);
  const isUnified = useAtomValue(isUnifiedViewAtom);
  const { data: pending } = usePendingSends({
    account_id: isUnified || !accountId ? undefined : accountId,
  });
  // A row here can belong to any account whenever this banner isn't
  // scoped to one (unified view, or no account selected yet) -- worth
  // saying only once more than one account exists to tell apart.
  const { data: accounts } = useAccounts();
  const { data: identities } = useIdentities();
  const showAccount = (isUnified || !accountId) && (accounts?.length ?? 0) > 1;

  if (!pending || pending.length === 0) return null;

  // Laid over the page's header, so that the list below does not jump.
  return (
    <div className="relative z-30 h-0">
      <div className="absolute inset-x-0 bottom-0 shadow-sm">
      {pending.map((row) => (
        <PendingSendRow
          key={row.id}
          row={row}
          identities={identities}
          accountName={
            showAccount ? (accounts?.find((a) => a.id === row.account_id)?.name ?? null) : null
          }
        />
      ))}
      </div>
    </div>
  );
}

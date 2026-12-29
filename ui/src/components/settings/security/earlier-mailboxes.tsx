"use client";

/** Mailboxes the person set aside by starting over, and the way back. */

import { useState } from "react";
import { Archive } from "lucide-react";

import { CategoryHeader } from "@/components/settings/blocks";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { MailKeyForm } from "@/components/unlock/mail-key-form";
import { useMe } from "@/hooks/use-me";
import { useUnlockState } from "@/hooks/use-unlock";
import { api } from "@/lib/api";
import { formatFullDate } from "@/lib/format";
import type { ParkedMailbox } from "@/types/unlock";

export function EarlierMailboxes() {
  const { parked } = useUnlockState();
  const me = useMe();
  const [opening, setOpening] = useState<ParkedMailbox | null>(null);
  if (parked.length === 0) return null;
  return (
    <section className="flex flex-col gap-3">
      <CategoryHeader title="Earlier mailboxes" description="Each opens with the Mail Key it had." />
      {parked.map((mailbox) => (
        <div key={mailbox.id} className="flex items-center gap-3 rounded-lg border px-3 py-2 text-sm">
          <Archive className="h-4 w-4 shrink-0 text-muted-foreground" />
          <span className="flex-1">Set aside {formatFullDate(mailbox.parked_at)}</span>
          <Button size="sm" variant="outline" onClick={() => setOpening(mailbox)}>
            Bring it back…
          </Button>
        </div>
      ))}
      <Dialog open={opening !== null} onOpenChange={(open) => !open && setOpening(null)}>
        <DialogContent size="md">
          <DialogHeader>
            <DialogTitle>Bring the earlier mailbox back?</DialogTitle>
          </DialogHeader>
          <p className="text-muted-foreground">
            It comes back as it was, and the one in use now is set aside instead. Nothing is deleted
            either way.
          </p>
          <MailKeyForm
            account={me.email ?? me.display_name}
            submitLabel="Bring it back"
            autoFocus
            help="The Mail Key of the mailbox you set aside."
            onSubmit={async (key) => {
              if (!opening) return;
              await api.unlock.openParked(opening.id, key);
              // Everything on screen belongs to the other mailbox.
              window.location.assign("/");
            }}
          />
        </DialogContent>
      </Dialog>
    </section>
  );
}

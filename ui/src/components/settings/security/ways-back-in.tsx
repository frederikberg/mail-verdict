"use client";

import { useState } from "react";
import { CircleAlert, CircleCheck, KeyRound } from "lucide-react";

import { CategoryHeader } from "@/components/settings/blocks";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { MailKeyForm } from "@/components/unlock/mail-key-form";
import { useAccessGate } from "@/components/user-gate";
import { useMe } from "@/hooks/use-me";
import { useToast } from "@/hooks/use-toast";
import { useUnlockState, useWaysInChange } from "@/hooks/use-unlock";
import { api } from "@/lib/api";

const MAIL_KEY_STATE = {
  none: "None yet",
  unproven: "Not checked yet",
  proven: "Saved and checked",
} as const;

export function WaysBackIn() {
  const { ways_in: waysIn } = useUnlockState();
  const me = useMe();
  const { makeNewMailKey } = useAccessGate();
  const { push } = useToast();
  const [checking, setChecking] = useState(false);
  const [replacing, setReplacing] = useState(false);
  const prove = useWaysInChange((key: string) => api.unlock.proveMailKey(key));
  if (!waysIn) return null;

  const isSafe = waysIn.proven >= 2 && !waysIn.custody;
  const Icon = isSafe ? CircleCheck : CircleAlert;
  return (
    <section className="flex flex-col gap-3">
      <CategoryHeader title="Ways back in" />
      <div className="flex flex-col gap-3 rounded-xl bg-card p-4 text-sm ring-1 ring-foreground/10">
        <p data-testid="ways-in" className="flex items-start gap-2">
          <Icon
            className={`mt-0.5 h-4 w-4 shrink-0 ${isSafe ? "text-green-700 dark:text-green-400" : "text-amber-600 dark:text-amber-400"}`}
          />
          <span>
            {waysIn.custody
              ? "Not protected yet. Whoever runs this server can still open your mailbox, until you have two ways in of your own: this browser, and your Mail Key or a second device."
              : isSafe
                ? `You have ${waysIn.proven} ways in. Losing one of them loses nothing.`
                : "If this browser is lost or its data is cleared, there is no sure way back into this mailbox. Check your Mail Key, or set up a second device."}
          </span>
        </p>
        <div className="flex flex-wrap items-center gap-x-3 gap-y-2 border-t pt-3">
          <KeyRound className="h-4 w-4 shrink-0 text-muted-foreground" />
          <span className="font-medium">Mail Key</span>
          <span className="flex-1 text-muted-foreground">{MAIL_KEY_STATE[waysIn.mail_key]}</span>
          <div className="flex flex-wrap gap-2">
            {waysIn.mail_key === "unproven" && (
              <Button size="sm" onClick={() => setChecking(true)}>
                Check your Mail Key
              </Button>
            )}
            <Button size="sm" variant="outline" onClick={() => setReplacing(true)}>
              Make a new one
            </Button>
          </div>
        </div>
      </div>
      <Dialog open={checking} onOpenChange={setChecking}>
        <DialogContent size="md">
          <DialogHeader>
            <DialogTitle>Check your Mail Key</DialogTitle>
          </DialogHeader>
          <p className="text-muted-foreground">
            Fill in the Mail Key you saved. From then on it is a way back in you can count on.
          </p>
          <MailKeyForm
            account={me.email ?? me.display_name}
            submitLabel="Check"
            autoFocus
            onSubmit={async (key) => {
              await prove.mutateAsync(key);
              setChecking(false);
              push("Your Mail Key is saved and checked", "success");
            }}
          />
          <p className="text-xs text-muted-foreground">
            Not to be found? Make a new one; you do not need the old one for it.
          </p>
        </DialogContent>
      </Dialog>
      <ConfirmDialog
        open={replacing}
        onOpenChange={setReplacing}
        title="Make a new Mail Key?"
        description="It replaces the one before, which opens nothing any more. You do not need the old one for it."
        confirmLabel="Make a new one"
        confirmVariant="default"
        onConfirm={() => {
          setReplacing(false);
          makeNewMailKey();
        }}
      />
    </section>
  );
}

"use client";

import { useState } from "react";

import { CategoryHeader } from "@/components/settings/blocks";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { useToast } from "@/hooks/use-toast";
import { useWaysInChange } from "@/hooks/use-unlock";
import { api } from "@/lib/api";
import { unlockProblem } from "@/lib/unlock/words";

export function ChangeAllLocks() {
  const { push } = useToast();
  const [asking, setAsking] = useState(false);
  const change = useWaysInChange((_: void) => api.unlock.changeAllLocks([]));
  return (
    <section className="flex flex-col items-start gap-3">
      <CategoryHeader
        title="Change all locks"
        description="For when somebody may have got hold of a copy of the server or of a key. Everything is encrypted with new keys; your devices and your Mail Key go on working. For a lost device, choose Lost or stolen when you remove it in the list above; that changes the locks too."
      />
      <Button variant="outline" size="sm" onClick={() => setAsking(true)}>
        Change all locks…
      </Button>
      <ConfirmDialog
        open={asking}
        onOpenChange={setAsking}
        title="Change all locks?"
        description="Your mail is encrypted anew in the background, which takes a while and which you do not notice. Copies of the server made before still open with the ways in of that time."
        confirmLabel="Change all locks"
        confirmVariant="default"
        isConfirming={change.isPending}
        onConfirm={() =>
          change.mutate(undefined, {
            onSuccess: () => push("All locks are changed", "success"),
            onError: (err) =>
              push(unlockProblem(err, "That did not work. Try again in a moment."), "error"),
            onSettled: () => setAsking(false),
          })
        }
      />
    </section>
  );
}

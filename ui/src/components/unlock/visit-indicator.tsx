"use client";

/** On a borrowed computer: until when, and the button that ends it now. */

import { useState } from "react";
import { DoorOpen, Loader2 } from "lucide-react";

import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { useAccessGate } from "@/components/user-gate";
import { useToast } from "@/hooks/use-toast";
import { useUnlockState } from "@/hooks/use-unlock";
import { useWaitingMails } from "@/hooks/use-unsent-mail";
import { formatMoment } from "@/lib/format";

export function VisitIndicator() {
  const { device } = useUnlockState();
  const { endVisit } = useAccessGate();
  const { push } = useToast();
  const [ending, setEnding] = useState(false);
  const [asking, setAsking] = useState(false);
  const unsent = useWaitingMails().length;

  if (!device?.visit) return null;
  const until = device.expires_at && formatMoment(device.expires_at);
  const end = () => {
    setEnding(true);
    endVisit().catch(() => {
      setEnding(false);
      push("The visit could not be ended. Try again, or close the browser.", "error");
    });
  };
  return (
    <>
      <Button
        variant="outline"
        size="sm"
        disabled={ending}
        title={until ? `Just this visit, until ${until}` : "Just this visit"}
        onClick={() => (unsent > 0 ? setAsking(true) : end())}
      >
        {ending ? <Loader2 className="animate-spin" /> : <DoorOpen />} End visit
      </Button>
      <ConfirmDialog
        open={asking}
        onOpenChange={setAsking}
        title={unsent === 1 ? "End the visit with a mail not sent?" : `End the visit with ${unsent} mails not sent?`}
        description="Nothing of yours stays on this computer, and that includes what you wrote and did not send. Save it as a draft first if you want to keep it."
        confirmLabel="End visit"
        onConfirm={() => {
          setAsking(false);
          end();
        }}
      />
    </>
  );
}

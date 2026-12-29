"use client";

/** On a borrowed computer: until when, and the button that ends it now. */

import { useState } from "react";
import { DoorOpen, Loader2 } from "lucide-react";

import { Button } from "@/components/ui/button";
import { useAccessGate } from "@/components/user-gate";
import { useToast } from "@/hooks/use-toast";
import { useUnlockState } from "@/hooks/use-unlock";
import { formatMoment } from "@/lib/format";

export function VisitIndicator() {
  const { device } = useUnlockState();
  const { endVisit } = useAccessGate();
  const { push } = useToast();
  const [ending, setEnding] = useState(false);

  if (!device?.visit) return null;
  const until = device.expires_at && formatMoment(device.expires_at);
  return (
    <Button
      variant="outline"
      size="sm"
      disabled={ending}
      title={until ? `Just this visit, until ${until}` : "Just this visit"}
      onClick={() => {
        setEnding(true);
        endVisit().catch(() => {
          setEnding(false);
          push("The visit could not be ended. Try again, or close the browser.", "error");
        });
      }}
    >
      {ending ? <Loader2 className="animate-spin" /> : <DoorOpen />} End visit
    </Button>
  );
}

"use client";

/**
 * The one calm card while a person has a single way into their mailbox: a day
 * after set-up at the earliest, and put off for a week with "Later". Also
 * where this browser's upkeep runs, as both follow its state.
 */

import { useState } from "react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { KeyRound } from "lucide-react";

import { Button } from "@/components/ui/button";
import { useAiProviders, useOpenAiProviders } from "@/hooks/use-ai-providers";
import { useAccessUpkeep, useUnlockState } from "@/hooks/use-unlock";
import { mayRemind, remindInDays } from "@/lib/unlock/mail-key-shown";

export function WaysInCard() {
  const { ways_in: waysIn, device } = useUnlockState();
  const pathname = usePathname();
  const [later, setLater] = useState(false);
  const { isPending: mayStillAsk } = useAiProviders();
  const asking = useOpenAiProviders().length > 0;
  const [askedFirst, setAskedFirst] = useState(false);
  useAccessUpkeep();

  // One thing at a time: the question about AI providers goes first, and its
  // answer does not bring up the next card under the finger that gave it.
  if (asking && !askedFirst) setAskedFirst(true);
  if (mayStillAsk || asking || askedFirst) return null;
  if (!waysIn || waysIn.proven >= 2 || device?.visit || later || !mayRemind()) return null;
  // The Security page says the same, with what to do about it.
  if (pathname.startsWith("/settings/security")) return null;
  return (
    <div
      data-testid="ways-in-card"
      className="flex flex-wrap items-center gap-x-3 gap-y-1.5 border-b bg-accent/50 px-3 py-2 text-sm"
    >
      <KeyRound className="h-4 w-4 shrink-0 text-muted-foreground" />
      <p className="min-w-0 flex-1 basis-60">
        {waysIn.custody
          ? "Your mailbox is not protected yet: whoever runs this server can still open it. Check your Mail Key once to change that."
          : "This browser is your only sure way into your mailbox. Check your Mail Key once, or set up a second device."}
      </p>
      <div className="flex gap-2">
        <Button size="sm" nativeButton={false} render={<Link href="/settings/security" />}>
          Open Security
        </Button>
        <Button
          size="sm"
          variant="ghost"
          onClick={() => {
            remindInDays(7);
            setLater(true);
          }}
        >
          Later
        </Button>
      </div>
    </div>
  );
}

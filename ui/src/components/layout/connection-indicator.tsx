"use client";

import { useAtomValue } from "jotai";
import { Tooltip, TooltipTrigger, TooltipContent } from "@/components/ui/tooltip";
import { sseConnectionStateAtom, type ConnectionState } from "@/store/connection-atom";
import { RefreshCw } from "lucide-react";
import { useCatchingUp, useNoteCaughtUp } from "@/hooks/use-unlock";
import { catchingUpText } from "@/lib/unlock/catching-up";
import { cn } from "@/lib/utils";

const STATE_CONFIG: Record<Exclude<ConnectionState, "connected">, { color: string; label: string }> = {
  reconnecting: { color: "bg-yellow-500 animate-pulse", label: "Reconnecting..." },
  disconnected: { color: "bg-red-500", label: "Disconnected" },
};

/**
 * Small dot indicator showing SSE connection health -- absent while
 * healthy. A permanent "Connected" said nothing actionable and occupied
 * the header's most valuable strip of screen on every page and every
 * viewport; the header now only ever shows this when there is something
 * for the reader to notice: a broken connection, or since when the server is
 * catching up after it was locked.
 */
export function ConnectionIndicator() {
  const state = useAtomValue(sseConnectionStateAtom);
  const gap = useCatchingUp();
  useNoteCaughtUp(gap);
  const { shown, since } = gap;
  // Says more than that the stream broke, which is part of the same gap.
  if (shown) {
    return (
      <span role="status" className="flex items-center gap-1.5 px-2 py-1 text-xs whitespace-nowrap text-muted-foreground">
        <RefreshCw className="h-3 w-3 animate-spin [animation-duration:3s]" />
        {catchingUpText(since)}
      </span>
    );
  }
  if (state === "connected") return null;
  const { color, label } = STATE_CONFIG[state];

  return (
    <Tooltip>
      <TooltipTrigger
        className="flex items-center gap-1.5 px-2 py-1"
        aria-label={`Connection status: ${label}`}
      >
        <div className={cn("h-2 w-2 rounded-full", color)} />
        <span className="hidden text-xs text-muted-foreground sm:inline">
          {label}
        </span>
      </TooltipTrigger>
      <TooltipContent side="bottom">
        SSE connection: {label}
      </TooltipContent>
    </Tooltip>
  );
}

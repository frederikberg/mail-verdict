"use client";

import { LockOpen } from "lucide-react";

import { CategoryHeader } from "@/components/settings/blocks";
import { deviceName } from "@/components/settings/security/device-list";
import { useDevices, useUnlockHistory } from "@/hooks/use-unlock";
import { formatMoment } from "@/lib/format";

const SHOWN = 10;
const BY_KIND: Record<string, string> = {
  phone: "a phone",
  browser: "a browser",
  mail_key: "your Mail Key",
  agent: "an agent",
};

/** When everything had restarted at once and a device unlocked the server. */
export function UnlockHistory() {
  const { data: history } = useUnlockHistory();
  const { data: devices } = useDevices();
  const unlocks = history?.filter((entry) => entry.cause === "cold_start").slice(0, SHOWN);

  return (
    <section className="flex flex-col gap-3">
      <CategoryHeader
        title="After a restart"
        description="When everything restarts at once, the server waits for one of your devices. No mail is lost meanwhile."
      />
      {unlocks?.length === 0 && (
        <p className="text-sm text-muted-foreground">It has not happened yet.</p>
      )}
      {unlocks && unlocks.length > 0 && (
        <ul className="flex flex-col gap-1.5 text-sm">
          {unlocks.map((entry) => {
            const device = devices?.find((d) => d.id === entry.opener_id);
            const by = device ? deviceName(device) : (BY_KIND[entry.kind ?? ""] ?? "a device");
            return (
              <li key={entry.at} data-testid="unlock" className="flex items-start gap-2">
                <LockOpen className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground" />
                <span>
                  {formatMoment(entry.at)}, unlocked by {by}
                  {entry.locked_since && (
                    <span className="text-muted-foreground">
                      {" "}
                      · waiting since {formatMoment(entry.locked_since)}
                    </span>
                  )}
                </span>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}

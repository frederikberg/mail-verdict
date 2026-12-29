"use client";

/**
 * Settings > Security: the ways back into the mailbox, the one list of
 * devices, access keys with their agent keys, what whoever runs the server
 * can see, and when the server had to be unlocked.
 */

import Link from "next/link";
import { ChevronRight, Eye } from "lucide-react";

import { CategoryHeader } from "@/components/settings/blocks";
import { AccessKeys } from "@/components/settings/security/access-keys";
import { ChangeAllLocks } from "@/components/settings/security/change-all-locks";
import { DeviceList } from "@/components/settings/security/device-list";
import { EarlierMailboxes } from "@/components/settings/security/earlier-mailboxes";
import { UnlockHistory } from "@/components/settings/security/unlock-history";
import { WaysBackIn } from "@/components/settings/security/ways-back-in";

export function SecuritySettings() {
  return (
    <div className="flex flex-col gap-6">
      <WaysBackIn />
      <DeviceList />
      <AccessKeys />
      <section className="flex flex-col gap-3">
        <CategoryHeader title="What the operator can see" />
        <Link
          href="/settings/security/operator"
          prefetch={false}
          className="flex items-center gap-3 rounded-lg border px-3 py-3 text-sm hover:bg-accent/60"
        >
          <Eye className="h-4 w-4 shrink-0 text-muted-foreground" />
          <span className="flex-1">
            What is encrypted, and what whoever runs this server can still see of your mailbox
          </span>
          <ChevronRight className="h-4 w-4 shrink-0 text-muted-foreground" />
        </Link>
      </section>
      <UnlockHistory />
      <ChangeAllLocks />
      <EarlierMailboxes />
    </div>
  );
}

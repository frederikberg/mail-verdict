"use client";

import { Suspense } from "react";
import { useSearchParams } from "next/navigation";
import { ClientOnly } from "@/components/client-only";
import { AddAccount } from "@/components/assistant/add-account";
import { SettingsShell } from "@/components/settings/settings-shell";

export default function AddAccountRoute() {
  return (
    <SettingsShell area="settings" category="accounts">
      <ClientOnly>
        <Suspense fallback={null}>
          <AddAccountInner />
        </Suspense>
      </ClientOnly>
    </SettingsShell>
  );
}

/** `?kind=dav` adds a calendar and contacts server, anything else a mail
 * account. */
function AddAccountInner() {
  const params = useSearchParams();
  return <AddAccount kind={params.get("kind") === "dav" ? "dav" : "mail"} />;
}

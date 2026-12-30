"use client";

/** Why the assistant cannot answer, with the way out for whoever can take it:
 * an administrator adds the missing key, anyone else is told who does. */

import Link from "next/link";
import { useIsAdmin } from "@/hooks/use-me";
import { unavailableWords } from "@/lib/assistant/words";

export function UnavailableWords({ reason }: { reason: string | null | undefined }) {
  const isAdmin = useIsAdmin();
  if (reason !== "no_provider_key" || !isAdmin) return unavailableWords(reason);
  return (
    <>
      The assistant needs an AI provider key, and none is set up.{" "}
      <Link href="/admin/providers" prefetch={false} className="font-medium underline">Add a key</Link>.
    </>
  );
}

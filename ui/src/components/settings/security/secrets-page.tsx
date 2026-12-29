"use client";

import Link from "next/link";
import { ChevronLeft } from "lucide-react";

import { CategoryHeader } from "@/components/settings/blocks";
import { SecretsCard } from "@/components/settings/secrets-card";

export function SecretsPage() {
  return (
    <div className="flex flex-col gap-5">
      <Link
        href="/settings/security"
        prefetch={false}
        className="flex items-center gap-1 text-sm text-muted-foreground hover:text-foreground"
      >
        <ChevronLeft className="h-4 w-4" /> Security
      </Link>
      <CategoryHeader
        title="Passwords for rules"
        description="A rule that passes mail on to another service can need a password or token there. Kept here under a name, it never stands in the rule itself."
      />
      <SecretsCard />
    </div>
  );
}

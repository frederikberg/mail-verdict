"use client";

/** The frame of every screen that stands in front of the mailbox. */

import type { ReactNode } from "react";
import { Loader2 } from "lucide-react";

export function Scene({ title, children }: { title?: ReactNode; children: ReactNode }) {
  return (
    <main className="flex min-h-0 flex-1 flex-col overflow-y-auto">
      <div className="m-auto flex w-full max-w-md flex-col gap-5 px-5 py-8 text-sm">
        {/* eslint-disable-next-line @next/next/no-img-element */}
        <img src="/icon.svg" alt="MailVerdict" className="h-10 w-10" />
        {title && <h1 className="text-2xl font-semibold">{title}</h1>}
        {children}
      </div>
    </main>
  );
}

/** A mailbox that is about to open, and says why it takes a moment. */
export function OpeningScene({ text }: { text: string }) {
  return (
    <main className="flex min-h-0 flex-1 flex-col items-center justify-center gap-4 text-sm">
      {/* eslint-disable-next-line @next/next/no-img-element */}
      <img src="/icon.svg" alt="MailVerdict" className="h-10 w-10" />
      <p role="status" className="flex items-center gap-2 text-muted-foreground">
        <Loader2 className="h-4 w-4 animate-spin" />
        {text}
      </p>
    </main>
  );
}

export function Problem({ children }: { children: ReactNode }) {
  return (
    <p role="alert" className="text-sm text-destructive">
      {children}
    </p>
  );
}

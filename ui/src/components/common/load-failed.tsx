"use client";

import { CloudAlert } from "lucide-react";

import { Button } from "@/components/ui/button";

/** Stands where a list or an item would be that could not be read, so that an
 * outage is never told as "nothing here". */
export function LoadFailed({
  what,
  query,
}: {
  /** The whole sentence: "The contacts could not be loaded." */
  what: string;
  query: { isFetching: boolean; refetch: () => unknown };
}) {
  return (
    <div
      role="alert"
      className="flex h-full flex-1 flex-col items-center justify-center gap-3 p-8 text-center text-muted-foreground"
    >
      <CloudAlert className="h-10 w-10 opacity-50" />
      <p className="text-sm">{what}</p>
      <Button
        variant="outline"
        size="sm"
        disabled={query.isFetching}
        onClick={() => void query.refetch()}
      >
        Try again
      </Button>
    </div>
  );
}

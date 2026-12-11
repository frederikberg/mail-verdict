"use client";

import type { DiffRow } from "@/types/api";

const ROW_STYLE: Record<DiffRow["op"], { sign: string; row: string; mark: string }> = {
  added: {
    sign: "+",
    row: "bg-green-500/15 text-green-900 dark:text-green-200",
    mark: "rounded-sm bg-green-500/40",
  },
  removed: {
    sign: "−",
    row: "bg-red-500/15 text-red-900 dark:text-red-200",
    mark: "rounded-sm bg-red-500/40",
  },
  context: { sign: " ", row: "text-muted-foreground", mark: "" },
  gap: { sign: "", row: "", mark: "" },
};

/** A rule's JSON as a diff: removed lines red, added green, the changed
 * characters inside a replaced line marked, and long unchanged stretches
 * folded into a count. */
export function RuleDiff({ rows }: { rows: DiffRow[] }) {
  return (
    <div
      data-testid="rule-diff"
      className="max-h-80 overflow-auto rounded-md border bg-muted/40 py-1 font-mono text-xs"
    >
      {rows.map((row, i) => {
        if (row.op === "gap") {
          return (
            <div key={i} className="px-2 py-0.5 text-muted-foreground/70 select-none">
              ⋯ {row.skipped} unchanged line{row.skipped === 1 ? "" : "s"}
            </div>
          );
        }
        const style = ROW_STYLE[row.op] ?? ROW_STYLE.context;
        return (
          <div
            key={i}
            data-op={row.op}
            className={`flex gap-2 px-2 whitespace-pre-wrap break-all ${style.row}`}
          >
            <span aria-hidden className="w-2 shrink-0 select-none">
              {style.sign}
            </span>
            <span className="min-w-0">
              {row.segments.map((segment, j) =>
                segment.changed ? (
                  <mark key={j} className={`text-inherit ${style.mark}`}>
                    {segment.text}
                  </mark>
                ) : (
                  <span key={j}>{segment.text}</span>
                ),
              )}
            </span>
          </div>
        );
      })}
    </div>
  );
}

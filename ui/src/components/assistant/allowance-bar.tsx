"use client";

import { allowanceTone, type AllowanceTone } from "@/lib/assistant/words";
import { cn } from "@/lib/utils";

const FILL: Record<AllowanceTone, string> = {
  normal: "bg-primary",
  low: "bg-amber-500",
  exhausted: "bg-red-600",
};

/** How much of a monthly allowance is used, as a bar: amber from 80
 * percent, red once used up. */
export function AllowanceBar({
  usedFraction,
  exhausted = false,
  label,
  className,
}: {
  usedFraction: number;
  exhausted?: boolean;
  /** What the bar is announced as. */
  label: string;
  className?: string;
}) {
  const tone = allowanceTone({ used_fraction: usedFraction, exhausted });
  const percent = Math.max(0, Math.min(100, Math.round(usedFraction * 100)));
  return (
    <div
      role="progressbar"
      aria-label={label}
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={percent}
      data-tone={tone}
      className={cn("h-2 overflow-hidden rounded-full bg-muted", className)}
    >
      <div className={cn("h-full transition-[width]", FILL[tone])} style={{ width: `${percent}%` }} />
    </div>
  );
}

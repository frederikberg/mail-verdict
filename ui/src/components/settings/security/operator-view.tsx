"use client";

/** "What the operator can see": the server's own text, which follows from
 * what every column of its database holds. No sentence about the database is
 * written here. */

import Link from "next/link";
import {
  Bell,
  CalendarDays,
  ChevronLeft,
  CircleAlert,
  Cog,
  Eye,
  Filter,
  LockKeyhole,
  Mail,
  MonitorSmartphone,
  Package,
  Send,
  Shapes,
  Sparkles,
  type LucideIcon,
} from "lucide-react";

import { CategoryHeader } from "@/components/settings/blocks";
import { Skeleton } from "@/components/ui/skeleton";
import { Problem } from "@/components/unlock/scene";
import { useOperatorView } from "@/hooks/use-unlock";
import type { OperatorView } from "@/types/unlock";

const ICONS: Record<string, LucideIcon> = {
  mail: Mail,
  sending: Send,
  calendar: CalendarDays,
  orders: Package,
  sorting: Filter,
  assistant: Sparkles,
  alerts: Bell,
  devices: MonitorSmartphone,
  service: Cog,
};

export function OperatorViewPage() {
  const { data: view, error } = useOperatorView();
  return (
    <div className="flex flex-col gap-5 text-sm">
      <Link
        href="/settings/security"
        prefetch={false}
        className="flex items-center gap-1 text-muted-foreground hover:text-foreground"
      >
        <ChevronLeft className="h-4 w-4" /> Security
      </Link>
      <CategoryHeader title="What the operator can see" description="The operator is whoever runs this server." />
      {!view && !error && <Skeleton className="h-64 w-full" />}
      {!view && error && <Problem>This could not be loaded.</Problem>}
      {view && (
        <>
          <p className="max-w-2xl text-base">{view.summary}</p>
          {view.now && (
            <p className="flex max-w-2xl items-start gap-2 rounded-lg border border-amber-500/50 bg-amber-500/10 p-3 font-medium">
              <CircleAlert className="mt-0.5 h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" />
              {view.now}
            </p>
          )}
          <p className="max-w-2xl">
            Once you have agreed, the text of your mail also goes to the AI provider the operator chose,
            whenever MailVerdict sorts, searches or answers with AI.
          </p>
          <div className="flex flex-col gap-3">
            {view.parts.map((part) => (
              <Part key={part.id} part={part} view={view} />
            ))}
          </div>
          <section className="flex max-w-2xl flex-col gap-2">
            <h3 className="text-base font-semibold">What remains possible in spite of it</h3>
            <ul className="flex list-disc flex-col gap-1.5 pl-5">
              {view.beyond.map((line) => (
                <li key={line}>{line}</li>
              ))}
            </ul>
          </section>
        </>
      )}
    </div>
  );
}

function Part({ part, view }: { part: OperatorView["parts"][number]; view: OperatorView }) {
  const Icon = ICONS[part.id] ?? Shapes;
  return (
    <section
      data-testid="operator-part"
      className="flex flex-col gap-3 rounded-xl bg-card p-4 ring-1 ring-foreground/10"
    >
      <h3 className="flex items-center gap-2 text-base font-medium">
        <Icon className="h-4 w-4 text-muted-foreground" /> {part.title}
      </h3>
      {part.locked && (
        <p className="flex items-start gap-2">
          <LockKeyhole className="mt-0.5 h-4 w-4 shrink-0 text-green-700 dark:text-green-400" />
          <span>
            <span className="font-medium">Encrypted: </span>
            {part.locked}
          </span>
        </p>
      )}
      <p className="flex items-start gap-2">
        <Eye className="mt-0.5 h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" />
        <span>
          <span className="font-medium">Can be seen: </span>
          {part.seen}
        </span>
      </p>
      {part.can_open.length > 0 && (
        <div className="flex flex-col gap-1">
          <p>{view.can_open_means}</p>
          <ul className="list-disc pl-5">
            {part.can_open.map((line) => (
              <li key={line}>{line}</li>
            ))}
          </ul>
        </div>
      )}
      {part.details.length > 0 && (
        <details>
          <summary className="cursor-pointer text-muted-foreground">Every single thing</summary>
          <div className="mt-2 flex flex-col gap-3">
            {part.details.map((detail) => (
              <div key={detail.about}>
                <h4 className="font-medium">{detail.about}</h4>
                <ul className="list-disc pl-5 text-muted-foreground">
                  {detail.visible.map((line) => (
                    <li key={line}>{line}</li>
                  ))}
                </ul>
              </div>
            ))}
            {part.compares && <p className="text-muted-foreground">{view.compares_means}</p>}
          </div>
        </details>
      )}
    </section>
  );
}

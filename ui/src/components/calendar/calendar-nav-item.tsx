"use client";

/** The calendar's entry in the app sidebar, with how many invitations wait
 * for an answer beside it -- the same count the calendar's own Invitations
 * button carries. */

import Link from "next/link";
import { CalendarDays } from "lucide-react";

import { SidebarMenuButton, SidebarMenuItem } from "@/components/ui/sidebar";
import { useInvitationCount } from "@/hooks/use-invitation";

export function CalendarNavItem({ active }: { active: boolean }) {
  const { data } = useInvitationCount();
  const waiting = data?.count ?? 0;
  const words = `${waiting} invitation${waiting === 1 ? "" : "s"} waiting`;
  return (
    <SidebarMenuItem>
      <SidebarMenuButton
        render={<Link href="/calendar" prefetch={false} />}
        isActive={active}
        tooltip={waiting > 0 ? `Calendar: ${words}` : "Calendar"}
      >
        <span className="relative">
          <CalendarDays className="h-4 w-4" />
          {waiting > 0 && (
            // Only on the collapsed rail, where the words beside it are hidden.
            <span
              aria-hidden
              className="absolute -right-0.5 -top-0.5 hidden h-2 w-2 rounded-full bg-amber-500 ring-2 ring-sidebar group-data-[collapsible=icon]:block"
            />
          )}
        </span>
        <span>Calendar</span>
        {waiting > 0 && (
          <span
            className="ml-auto text-xs font-medium text-amber-700 dark:text-amber-400"
            title={words}
            aria-label={words}
          >
            {waiting}
          </span>
        )}
      </SidebarMenuButton>
    </SidebarMenuItem>
  );
}

"use client";

import { useState } from "react";
import { useAtom, useAtomValue, useSetAtom } from "jotai";
import { AlertTriangle, ChevronLeft, ChevronRight, Plus } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { EventEditor } from "@/components/calendar/event-editor";
import { EventSearchField } from "@/components/calendar/event-search";
import { InvitationsPanel } from "@/components/calendar/invitations-panel";
import { MonthYearPicker } from "@/components/calendar/month-year-picker";
import {
  calendarDateAtom,
  calendarTruncatedAtom,
  calendarViewAtom,
  effectiveCalendarView,
  scrollToNowAtom,
  type CalendarViewMode,
} from "@/lib/atoms";
import { addDays, addMonths, addWeeks, format, monthChunkKey, startOfWeek, weekNumber } from "@/lib/dates";
import { useCalendarNavigate } from "@/hooks/use-calendar-navigate";
import { useCalendarShortcuts } from "@/hooks/use-calendar-shortcuts";
import { useCachedEventChunk } from "@/hooks/use-events";
import { useIsMobile } from "@/hooks/use-mobile";

const VIEWS: { value: CalendarViewMode; label: string }[] = [
  { value: "day", label: "Day" },
  { value: "week", label: "Week" },
  { value: "month", label: "Month" },
  { value: "agenda", label: "Agenda" },
];

function titleFor(view: CalendarViewMode, date: Date): string {
  if (view === "day") return format(date, "EEEE, d MMMM yyyy");
  if (view === "week") {
    const start = startOfWeek(date, { weekStartsOn: 1 });
    const end = addDays(start, 6);
    const range = format(start, "d MMM") + " – " + format(end, "d MMM yyyy");
    return `${range} (Week ${weekNumber(date)})`;
  }
  return format(date, "MMMM yyyy");
}

export function CalendarToolbar() {
  const [view] = useAtom(calendarViewAtom);
  const [date] = useAtom(calendarDateAtom);
  const navigate = useCalendarNavigate();
  const [createOpen, setCreateOpen] = useState(false);
  const scrollToNow = useSetAtom(scrollToNowAtom);
  const isMobile = useIsMobile();
  // calendarDateAtom tracks the month view's own scroll position (see
  // month-scroller.tsx), so it is already a good proxy for "the month
  // currently on screen" even before the toolbar's own navigation moves
  // it -- reading the same chunk the month view itself renders from,
  // never fetching it.
  const { data: monthEvents } = useCachedEventChunk(monthChunkKey(date));
  // Month reads its own anchor chunk directly, the same one it is already
  // subscribed to for other reasons (see the comment above); every other
  // view reports through calendarTruncatedAtom instead, since the toolbar
  // has no other way to reach whichever range view happens to be mounted.
  const rangeTruncated = useAtomValue(calendarTruncatedAtom);
  const showTruncationWarning =
    view === "month" ? monthEvents?.truncated === true : rangeTruncated;

  // push: false -- prev/next never spends a history entry (navigate()'s
  // default push is for the changes worth one), but still keeps the URL
  // in step via replace.
  const visibleViews = isMobile ? VIEWS.filter((v) => v.value !== "week") : VIEWS;
  const effectiveView = effectiveCalendarView(view, isMobile);

  const step = (dir: 1 | -1) => {
    if (effectiveView === "day") navigate({ date: addDays(date, dir) }, { push: false });
    else if (effectiveView === "week") navigate({ date: addWeeks(date, dir) }, { push: false });
    else navigate({ date: addMonths(date, dir) }, { push: false });
  };

  useCalendarShortcuts({ onCreate: () => setCreateOpen(true) });

  return (
    <div className="flex flex-wrap items-center gap-2 border-b px-3 py-1.5">
      <Button variant="outline" size="sm" onClick={() => {
        navigate({ date: new Date() });
        scrollToNow((n) => n + 1);
      }}>
        Today
      </Button>
      <div className="flex items-center gap-0.5">
        <Button variant="ghost" size="icon-sm" aria-label="Previous" onClick={() => step(-1)}>
          <ChevronLeft className="h-4 w-4" />
        </Button>
        <Button variant="ghost" size="icon-sm" aria-label="Next" onClick={() => step(1)}>
          <ChevronRight className="h-4 w-4" />
        </Button>
      </div>
      <MonthYearPicker anchor={date} onSelect={(d) => navigate({ date: d })}>
        <span
          className="rounded px-1 text-sm font-medium hover:bg-muted"
          data-testid="calendar-toolbar-title"
        >
          {titleFor(effectiveView, date)}
        </span>
      </MonthYearPicker>
      {showTruncationWarning && (
        <Tooltip>
          <TooltipTrigger aria-label="Some events could not be loaded in time">
            <AlertTriangle className="h-4 w-4 text-amber-500" />
          </TooltipTrigger>
          <TooltipContent side="bottom">
            This range has too much to expand in time -- some events may be missing.
          </TooltipContent>
        </Tooltip>
      )}

      <div className="ml-auto flex flex-wrap items-center justify-end gap-2">
        <EventSearchField className="w-40 sm:w-56" />
        <InvitationsPanel compact={isMobile === true} />
        <Tabs
          value={effectiveView}
          onValueChange={(v) => v && navigate({ view: v as CalendarViewMode })}
        >
          <TabsList>
            {visibleViews.map((v) => (
              <TabsTrigger key={v.value} value={v.value}>
                {v.label}
              </TabsTrigger>
            ))}
          </TabsList>
        </Tabs>
        <Button size="sm" className="gap-1" onClick={() => setCreateOpen(true)}>
          <Plus className="h-4 w-4" />
          New event
        </Button>
      </div>

      <EventEditor
        open={createOpen}
        onOpenChange={setCreateOpen}
        mode="create"
        defaultDate={date}
        onContinue={() => setCreateOpen(true)}
      />
    </div>
  );
}

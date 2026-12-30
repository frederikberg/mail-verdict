"use client";

import { useCallback, useEffect, useRef } from "react";
import { useAtom, useAtomValue, useSetAtom, useStore } from "jotai";
import { CalendarToolbar } from "@/components/calendar/calendar-toolbar";
import { MonthScroller } from "@/components/calendar/month-scroller";
import { TimeGrid } from "@/components/calendar/time-grid";
import { AgendaList } from "@/components/calendar/agenda-list";
import { EventPopover } from "@/components/calendar/event-popover";
import { EventSearchResults } from "@/components/calendar/event-search";
import type { SelectEventHandler } from "@/components/calendar/layout";
import { useCalendarNavigate } from "@/hooks/use-calendar-navigate";
import { useCalendarUrlSync } from "@/hooks/use-calendar-url-sync";
import { useTodayFollower } from "@/hooks/use-today";
import { useIsMobile } from "@/hooks/use-mobile";
import {
  calendarDateAtom,
  calendarReturnAtom,
  calendarViewAtom,
  effectiveCalendarView,
  eventPopoverAnchorAtom,
  selectedEventAtom,
} from "@/lib/atoms";
import { isSameDay } from "@/lib/dates";

export function CalendarPage() {
  useCalendarUrlSync();
  useTodayFollower();
  const [view] = useAtom(calendarViewAtom);
  const navigate = useCalendarNavigate();
  const setSelectedEvent = useSetAtom(selectedEventAtom);
  const setAnchor = useSetAtom(eventPopoverAnchorAtom);
  const isMobile = useIsMobile();

  // Closing an event the invitations list opened goes back to the day the
  // calendar stood on, unless the reader has since gone elsewhere.
  const store = useStore();
  const open = useAtomValue(selectedEventAtom) !== null;
  const wasOpenRef = useRef(false);
  useEffect(() => {
    const closed = wasOpenRef.current && !open;
    wasOpenRef.current = open;
    const back = store.get(calendarReturnAtom);
    if (!closed || !back) return;
    store.set(calendarReturnAtom, null);
    if (isSameDay(store.get(calendarDateAtom), back.to)) navigate({ date: back.from }, { push: false });
  }, [open, store, navigate]);

  const handleSelectEvent: SelectEventHandler = useCallback(
    (objectId, recurrenceId, evt) => {
      setSelectedEvent({ objectId, recurrenceId });
      if (evt) {
        setAnchor((evt.currentTarget as HTMLElement).getBoundingClientRect());
      } else {
        setAnchor(null);
      }
    },
    [setSelectedEvent, setAnchor],
  );

  const handleSelectDay = useCallback(
    (date: Date) => navigate({ view: "day", date }),
    [navigate],
  );

  const handleSelectWeek = useCallback(
    (date: Date) => navigate({ view: "week", date }),
    [navigate],
  );

  const effectiveView = effectiveCalendarView(view, isMobile);

  return (
    <div className="flex h-full flex-col overflow-hidden">
      <CalendarToolbar />
      <div className="relative min-h-0 flex-1 overflow-hidden">
        {effectiveView === "month" && (
          <MonthScroller
            compact={isMobile}
            onSelectEvent={handleSelectEvent}
            onSelectDay={handleSelectDay}
            onSelectWeek={handleSelectWeek}
          />
        )}
        {effectiveView === "week" && <TimeGrid dayCount={7} onSelectEvent={handleSelectEvent} />}
        {effectiveView === "day" && <TimeGrid dayCount={1} onSelectEvent={handleSelectEvent} />}
        {effectiveView === "agenda" && <AgendaList onSelectEvent={handleSelectEvent} />}
        <EventSearchResults />
      </div>
      <EventPopover />
    </div>
  );
}

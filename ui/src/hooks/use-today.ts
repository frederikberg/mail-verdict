"use client";

/** Keeps the calendar on the day it is: a tab left open over midnight moves
 * today's mark, and the day on show with it when that was today. */

import { useEffect } from "react";
import { useStore } from "jotai";
import { calendarDateAtom, todayAtom } from "@/lib/atoms";
import { isSameDay } from "@/lib/dates";
import { useCalendarNavigate } from "@/hooks/use-calendar-navigate";

/** How often a tab in view looks at the date. */
const CHECK_INTERVAL_MS = 15_000;

export function useTodayFollower(): void {
  const store = useStore();
  const navigate = useCalendarNavigate();
  useEffect(() => {
    const check = () => {
      const before = store.get(todayAtom);
      const now = new Date();
      if (isSameDay(before, now)) return;
      store.set(todayAtom, now);
      if (isSameDay(store.get(calendarDateAtom), before)) navigate({ date: now }, { push: false });
    };
    check();
    const timer = setInterval(check, CHECK_INTERVAL_MS);
    document.addEventListener("visibilitychange", check);
    window.addEventListener("focus", check);
    return () => {
      clearInterval(timer);
      document.removeEventListener("visibilitychange", check);
      window.removeEventListener("focus", check);
    };
  }, [store, navigate]);
}

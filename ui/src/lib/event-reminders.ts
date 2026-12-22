/**
 * What a reminder reads as and which ones a form offers, for timed and
 * all-day events alike. `offset_minutes` keeps iCalendar's sign: negative
 * is before the start, positive after it. An all-day event starts at
 * midnight of its day, so its offsets read as a day and a time of day:
 * +540 is "On the day at 09:00", -360 "The day before at 18:00".
 */

import { formatFullDate } from "@/lib/format";
import type { EventReminder } from "@/types/api";

/** The timed presets, as offsets: at the start, then before it. */
export const TIMED_PRESET_OFFSETS = [0, -5, -10, -15, -30, -60, -120, -1440, -2880, -10080];

/** The all-day presets: on the day at 09:00, the day before at 18:00, two
 * days before at 09:00, a week before at 09:00. A minutes-before preset
 * would ring the evening before (15 minutes before is 23:45). */
export const ALL_DAY_PRESET_OFFSETS = [540, -360, -2340, -9540];

const DAY = 1440;

export function presetOffsets(allDay: boolean): number[] {
  return allDay ? ALL_DAY_PRESET_OFFSETS : TIMED_PRESET_OFFSETS;
}

function plural(n: number, unit: string): string {
  return `${n} ${unit}${n === 1 ? "" : "s"}`;
}

/** The largest whole unit a span of minutes is written in. */
function span(minutes: number): string {
  if (minutes % 10080 === 0) return plural(minutes / 10080, "week");
  if (minutes % DAY === 0) return plural(minutes / DAY, "day");
  if (minutes % 60 === 0) return plural(minutes / 60, "hour");
  return plural(minutes, "minute");
}

export function timedOffsetLabel(offset: number): string {
  if (offset === 0) return "At time of event";
  return offset < 0 ? `${span(-offset)} before` : `${span(offset)} after the start`;
}

/** An all-day offset as the day it rings on (days before the event's day,
 * negative for after) and the minute of that day. */
export function allDayParts(offset: number): { daysBefore: number; minuteOfDay: number } {
  const minuteOfDay = ((offset % DAY) + DAY) % DAY;
  return { daysBefore: (minuteOfDay - offset) / DAY, minuteOfDay };
}

export function allDayOffset(daysBefore: number, minuteOfDay: number): number {
  return -daysBefore * DAY + minuteOfDay;
}

export function clockTime(minuteOfDay: number): string {
  const h = Math.floor(minuteOfDay / 60);
  const m = minuteOfDay % 60;
  return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}`;
}

export function allDayOffsetLabel(offset: number): string {
  const { daysBefore, minuteOfDay } = allDayParts(offset);
  const at = `at ${clockTime(minuteOfDay)}`;
  if (daysBefore === 0) return `On the day ${at}`;
  if (daysBefore === 1) return `The day before ${at}`;
  if (daysBefore === -1) return `The day after ${at}`;
  if (daysBefore < 0) return `${span(-daysBefore * DAY)} after ${at}`;
  return `${span(daysBefore * DAY)} before ${at}`;
}

export function offsetLabel(offset: number, allDay: boolean): string {
  return allDay ? allDayOffsetLabel(offset) : timedOffsetLabel(offset);
}

export function reminderLabel(reminder: EventReminder, allDay: boolean): string {
  if (reminder.offset_minutes === null) return `At ${formatFullDate(reminder.at)}`;
  return offsetLabel(reminder.offset_minutes, allDay);
}

/** The offset a freshly added reminder starts at: the first preset not
 * already used by a relative reminder on this event (15 minutes before
 * first for a timed one), the last preset once all are taken. */
export function nextReminderOffset(existing: EventReminder[], allDay: boolean): number {
  const used = new Set(existing.filter((r) => r.offset_minutes !== null).map((r) => r.offset_minutes));
  const presets = allDay ? ALL_DAY_PRESET_OFFSETS : [-15, ...TIMED_PRESET_OFFSETS];
  return presets.find((o) => !used.has(o)) ?? presets[presets.length - 1];
}

/** Two reminder lists set the same alarms, whatever the read-only fields
 * the server added to one of them. */
export function sameReminders(a: EventReminder[], b: EventReminder[]): boolean {
  const key = (r: EventReminder) =>
    r.offset_minutes !== null ? `o${r.offset_minutes}` : `a${new Date(r.at ?? "").getTime()}`;
  return a.length === b.length && a.every((r, i) => key(r) === key(b[i]));
}

/** What the reply confirmation's reminder row starts on: the event's own
 * reminders when it has any; else, for a timed event, the calendar's
 * usual reminder; else none -- the usual reminder counts minutes before
 * the start, which for an all-day event is the evening before. */
export function answerReminderDefault(
  event: { all_day: boolean; reminders: EventReminder[] },
  defaultMinutes: number | null | undefined,
): EventReminder[] {
  if (event.reminders.length > 0) {
    return event.reminders.map((r) => ({ offset_minutes: r.offset_minutes, at: r.at }));
  }
  if (!event.all_day && typeof defaultMinutes === "number") {
    return [{ offset_minutes: -defaultMinutes, at: null }];
  }
  return [];
}

/** The `reminders` an answer carries: only Accept and Tentative set any,
 * and only when the choice differs from what the event already holds --
 * left out, the stored alarms stay exactly as they are. */
export function answerReminders(
  answer: "accepted" | "tentative" | "declined",
  chosen: EventReminder[],
  event: { reminders: EventReminder[] },
): EventReminder[] | undefined {
  if (answer === "declined") return undefined;
  return sameReminders(chosen, event.reminders) ? undefined : chosen;
}

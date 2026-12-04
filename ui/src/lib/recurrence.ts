/**
 * Repeat rules (RFC 5545 RRULE) as the event editor offers them: read into
 * a form, written back, and described in a sentence.
 *
 * The form covers what calendars commonly create -- every n days, weeks on
 * chosen weekdays, months on a day of the month or an nth weekday, years --
 * with an end that is never, a day, or a number of times. A rule using
 * anything else (BYSETPOS, BYMONTH, BYYEARDAY, BYHOUR, several monthly
 * days...) is kept exactly as stored: `editable` is false for it, and only
 * choosing another rule replaces it.
 */

export type Freq = "DAILY" | "WEEKLY" | "MONTHLY" | "YEARLY";

/** Two-letter iCalendar weekday codes, Monday first. */
export const WEEKDAYS = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"] as const;
export type Weekday = (typeof WEEKDAYS)[number];

const WEEKDAY_NAME: Record<Weekday, string> = {
  MO: "Monday", TU: "Tuesday", WE: "Wednesday", TH: "Thursday", FR: "Friday",
  SA: "Saturday", SU: "Sunday",
};

const ORDINAL_WORD: Record<number, string> = {
  1: "first", 2: "second", 3: "third", 4: "fourth", 5: "fifth", [-1]: "last",
};

const MONTHS = [
  "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
];

export type RecurrenceEnd =
  | { kind: "never" }
  /** The last day an occurrence may fall on, as a local YYYY-MM-DD. */
  | { kind: "until"; date: string }
  | { kind: "count"; count: number };

export type MonthlyBy =
  | { kind: "monthday"; day: number }
  /** The nth weekday of the month; -1 for the last. */
  | { kind: "weekday"; nth: number; weekday: Weekday };

export interface Recurrence {
  freq: Freq;
  interval: number;
  /** WEEKLY only; empty means the start's own weekday. */
  weekdays: Weekday[];
  /** MONTHLY only; null means the start's own day of the month. */
  monthly: MonthlyBy | null;
  end: RecurrenceEnd;
  /** Whether the form shows the whole rule -- false when it carries parts
   * the form does not offer, which are then kept untouched. */
  editable: boolean;
  /** The rule as stored, for a rule that is not editable. */
  raw: string;
}

const KNOWN_PARTS = new Set(["FREQ", "INTERVAL", "BYDAY", "BYMONTHDAY", "UNTIL", "COUNT", "WKST"]);

function pad2(n: number): string {
  return String(n).padStart(2, "0");
}

/** A local Date's day as YYYY-MM-DD. */
export function localDay(d: Date): string {
  return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;
}

/** The weekday code of a local Date. */
export function weekdayOf(d: Date): Weekday {
  return WEEKDAYS[(d.getDay() + 6) % 7];
}

/** Which occurrence of its weekday within its month a day is: 1..5. */
export function nthOfMonth(d: Date): number {
  return Math.floor((d.getDate() - 1) / 7) + 1;
}

/** Whether no later day of the same weekday falls in its month. */
export function isLastOfMonth(d: Date): boolean {
  const next = new Date(d);
  next.setDate(d.getDate() + 7);
  return next.getMonth() !== d.getMonth();
}

function parseUntil(value: string): string | null {
  const m = /^(\d{4})(\d{2})(\d{2})(?:T(\d{2})(\d{2})(\d{2})(Z)?)?$/.exec(value);
  if (!m) return null;
  const [, y, mo, d, h, mi, s, z] = m;
  if (h === undefined || !z) return `${y}-${mo}-${d}`;
  // A UTC end instant names the day it falls on where the reader is.
  return localDay(new Date(Date.UTC(+y, +mo - 1, +d, +h, +mi, +s)));
}

/** Reads a stored rule; null for one whose frequency the editor does not
 * offer at all (SECONDLY..HOURLY), or that is not a rule. */
export function parseRrule(rrule: string): Recurrence | null {
  const parts = new Map<string, string>();
  for (const piece of rrule.replace(/^RRULE:/i, "").split(";")) {
    const [key, value] = piece.split("=");
    if (key && value !== undefined) parts.set(key.trim().toUpperCase(), value.trim().toUpperCase());
  }
  const freq = parts.get("FREQ");
  if (freq !== "DAILY" && freq !== "WEEKLY" && freq !== "MONTHLY" && freq !== "YEARLY") return null;

  let editable = [...parts.keys()].every((k) => KNOWN_PARTS.has(k));
  const interval = Math.max(1, Number(parts.get("INTERVAL") ?? "1") || 1);

  let end: RecurrenceEnd = { kind: "never" };
  const until = parts.get("UNTIL");
  const count = parts.get("COUNT");
  if (until) {
    const date = parseUntil(until);
    if (date) end = { kind: "until", date };
    else editable = false;
  } else if (count) {
    end = { kind: "count", count: Math.max(1, Number(count) || 1) };
  }

  const byDay = parts.get("BYDAY")?.split(",").filter(Boolean) ?? [];
  const byMonthDay = parts.get("BYMONTHDAY")?.split(",").filter(Boolean) ?? [];
  let weekdays: Weekday[] = [];
  let monthly: MonthlyBy | null = null;

  if (freq === "WEEKLY") {
    if (byMonthDay.length) editable = false;
    for (const code of byDay) {
      if ((WEEKDAYS as readonly string[]).includes(code)) weekdays.push(code as Weekday);
      else editable = false;
    }
    weekdays = WEEKDAYS.filter((w) => weekdays.includes(w));
  } else if (freq === "MONTHLY") {
    if (byDay.length === 1 && byMonthDay.length === 0) {
      const m = /^([+-]?\d)?(MO|TU|WE|TH|FR|SA|SU)$/.exec(byDay[0]);
      const nth = m?.[1] ? Number(m[1]) : NaN;
      if (m && (nth === -1 || (nth >= 1 && nth <= 5))) {
        monthly = { kind: "weekday", nth, weekday: m[2] as Weekday };
      } else {
        editable = false;
      }
    } else if (byMonthDay.length === 1 && byDay.length === 0) {
      const day = Number(byMonthDay[0]);
      if (day === -1 || (day >= 1 && day <= 31)) monthly = { kind: "monthday", day };
      else editable = false;
    } else if (byDay.length || byMonthDay.length) {
      editable = false;
    }
  } else if (byDay.length || byMonthDay.length) {
    // DAILY on chosen weekdays, or YEARLY narrowed further, is a rule the
    // form does not offer as such.
    editable = false;
  }

  return { freq, interval, weekdays, monthly, end, editable, raw: rrule };
}

function untilValue(date: string, allDay: boolean): string {
  const [y, m, d] = date.split("-").map(Number);
  if (allDay) return `${y}${pad2(m)}${pad2(d)}`;
  // The end of that local day, as the UTC instant RFC 5545 requires
  // alongside a zoned start.
  const iso = new Date(y, m - 1, d, 23, 59, 59).toISOString();
  return iso.replace(/[-:]/g, "").replace(/\.\d{3}/, "");
}

/** Writes a rule back; a rule the form could not show is returned as it
 * was stored. */
export function buildRrule(r: Recurrence, allDay: boolean): string {
  if (!r.editable) return r.raw;
  const parts = [`FREQ=${r.freq}`];
  if (r.interval > 1) parts.push(`INTERVAL=${r.interval}`);
  if (r.freq === "WEEKLY" && r.weekdays.length) parts.push(`BYDAY=${r.weekdays.join(",")}`);
  if (r.freq === "MONTHLY" && r.monthly) {
    parts.push(
      r.monthly.kind === "monthday"
        ? `BYMONTHDAY=${r.monthly.day}`
        : `BYDAY=${r.monthly.nth}${r.monthly.weekday}`,
    );
  }
  if (r.end.kind === "until") parts.push(`UNTIL=${untilValue(r.end.date, allDay)}`);
  if (r.end.kind === "count") parts.push(`COUNT=${r.end.count}`);
  return parts.join(";");
}

function ordinalDay(day: number): string {
  if (day === -1) return "last day";
  const suffix = day % 10 === 1 && day !== 11 ? "st"
    : day % 10 === 2 && day !== 12 ? "nd"
      : day % 10 === 3 && day !== 13 ? "rd" : "th";
  return `${day}${suffix}`;
}

function listWords(words: string[]): string {
  if (words.length <= 1) return words.join("");
  return `${words.slice(0, -1).join(", ")} and ${words[words.length - 1]}`;
}

function dayLabel(date: string): string {
  const [y, m, d] = date.split("-").map(Number);
  return `${d} ${MONTHS[m - 1]} ${y}`;
}

const UNIT: Record<Freq, string> = { DAILY: "day", WEEKLY: "week", MONTHLY: "month", YEARLY: "year" };

/** The rule as a sentence, read against the event's start (a local Date). */
export function describeRecurrence(r: Recurrence, start: Date): string {
  const every = r.interval === 1 ? `Every ${UNIT[r.freq]}` : `Every ${r.interval} ${UNIT[r.freq]}s`;
  let text = every;
  if (r.freq === "WEEKLY") {
    const days = r.weekdays.length ? r.weekdays : [weekdayOf(start)];
    const weekdaysOnly = days.length === 5 && !days.includes("SA") && !days.includes("SU");
    text = weekdaysOnly && r.interval === 1
      ? "Every weekday"
      : `${every} on ${listWords(days.map((w) => WEEKDAY_NAME[w]))}`;
  } else if (r.freq === "MONTHLY") {
    const by = r.monthly ?? { kind: "monthday", day: start.getDate() };
    text = by.kind === "monthday"
      ? `${every} on the ${ordinalDay(by.day)}`
      : `${every} on the ${ORDINAL_WORD[by.nth]} ${WEEKDAY_NAME[by.weekday]}`;
  } else if (r.freq === "YEARLY") {
    text = `${every} on ${start.getDate()} ${MONTHS[start.getMonth()]}`;
  }
  if (r.end.kind === "until") text += `, until ${dayLabel(r.end.date)}`;
  if (r.end.kind === "count") text += `, ${r.end.count} time${r.end.count === 1 ? "" : "s"}`;
  if (!r.editable) text += " (with further conditions)";
  return text;
}

/** A sentence for a stored rule, or null when it does not repeat. */
export function describeRrule(rrule: string | null, start: Date): string | null {
  if (!rrule) return null;
  const r = parseRrule(rrule);
  return r ? describeRecurrence(r, start) : `Repeats (${rrule})`;
}

export interface RecurrencePreset {
  label: string;
  rrule: string;
}

/** The common rules for an event starting on `start` (a local Date), each
 * named for that day: "Every week on Thursday", "Every month on the first
 * Thursday". */
export function recurrencePresets(start: Date): RecurrencePreset[] {
  const weekday = weekdayOf(start);
  const nth = nthOfMonth(start);
  const presets: RecurrencePreset[] = [
    { label: "Every day", rrule: "FREQ=DAILY" },
    { label: "Every weekday (Monday to Friday)", rrule: "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR" },
    { label: `Every week on ${WEEKDAY_NAME[weekday]}`, rrule: `FREQ=WEEKLY;BYDAY=${weekday}` },
    {
      label: `Every 2 weeks on ${WEEKDAY_NAME[weekday]}`,
      rrule: `FREQ=WEEKLY;INTERVAL=2;BYDAY=${weekday}`,
    },
    { label: `Every month on the ${ordinalDay(start.getDate())}`, rrule: `FREQ=MONTHLY;BYMONTHDAY=${start.getDate()}` },
  ];
  if (nth <= 4) {
    presets.push({
      label: `Every month on the ${ORDINAL_WORD[nth]} ${WEEKDAY_NAME[weekday]}`,
      rrule: `FREQ=MONTHLY;BYDAY=${nth}${weekday}`,
    });
  }
  if (isLastOfMonth(start)) {
    presets.push({
      label: `Every month on the last ${WEEKDAY_NAME[weekday]}`,
      rrule: `FREQ=MONTHLY;BYDAY=-1${weekday}`,
    });
  }
  presets.push({
    label: `Every year on ${start.getDate()} ${MONTHS[start.getMonth()]}`,
    rrule: "FREQ=YEARLY",
  });
  return presets;
}

/** The form's starting point when someone picks "Custom" with no rule yet:
 * weekly on the start's weekday, never ending. */
export function defaultRecurrence(start: Date): Recurrence {
  return {
    freq: "WEEKLY", interval: 1, weekdays: [weekdayOf(start)], monthly: null,
    end: { kind: "never" }, editable: true, raw: "",
  };
}

/** Two rules are the same when they read back identically -- so a stored
 * "FREQ=WEEKLY;BYDAY=TH;WKST=MO" still selects the matching preset. */
export function sameRule(a: string, b: string, allDay: boolean): boolean {
  const ra = parseRrule(a);
  const rb = parseRrule(b);
  if (!ra || !rb || !ra.editable || !rb.editable) return a === b;
  return buildRrule(ra, allDay) === buildRrule(rb, allDay);
}

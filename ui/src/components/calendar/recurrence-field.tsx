"use client";

/**
 * The event editor's Repeats control: the common rules named for the
 * event's own start day ("Every month on the first Thursday"), and a
 * custom form -- every n days, weeks on chosen weekdays, months on a day
 * or an nth weekday, years -- ending never, on a day, or after a number of
 * times. The rule always reads as one sentence under the control. A stored
 * rule the form cannot show in full is described and kept as it is until
 * another rule is chosen.
 */

import { useState } from "react";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { DateTimeField } from "@/components/ui/date-time-field";
import { toWholeDayValue, wholeDayIso } from "@/lib/dates";
import {
  WEEKDAYS,
  buildRrule,
  defaultRecurrence,
  describeRecurrence,
  isLastOfMonth,
  localDay,
  nthOfMonth,
  parseRrule,
  recurrencePresets,
  sameRule,
  weekdayOf,
  type Freq,
  type Recurrence,
  type RecurrenceEnd,
  type Weekday,
} from "@/lib/recurrence";
import { cn } from "@/lib/utils";

const UNITS: { freq: Freq; one: string; many: string }[] = [
  { freq: "DAILY", one: "day", many: "days" },
  { freq: "WEEKLY", one: "week", many: "weeks" },
  { freq: "MONTHLY", one: "month", many: "months" },
  { freq: "YEARLY", one: "year", many: "years" },
];

const WEEKDAY_SHORT: Record<Weekday, string> = {
  MO: "Mon", TU: "Tue", WE: "Wed", TH: "Thu", FR: "Fri", SA: "Sat", SU: "Sun",
};

const PILL =
  "rounded-md border px-2 py-1 text-xs transition-colors hover:bg-accent disabled:opacity-50";
const PILL_ON = "border-primary bg-primary text-primary-foreground hover:bg-primary/90";

interface RecurrenceFieldProps {
  /** The RRULE value, "" for none. */
  value: string;
  onChange: (rrule: string) => void;
  /** The event's start, as a local Date -- what the presets are named for. */
  start: Date;
  allDay: boolean;
  disabled?: boolean;
}

export function RecurrenceField({ value, onChange, start, allDay, disabled }: RecurrenceFieldProps) {
  const presets = recurrencePresets(start);
  const parsed = value ? parseRrule(value) : null;
  const matched = value ? presets.find((p) => sameRule(p.rrule, value, allDay)) : undefined;
  // Opened by choosing Custom; a rule that matches no preset is custom by
  // definition and shows the form without being asked.
  const [customAsked, setCustomAsked] = useState(false);
  const selectValue = !value ? "none" : matched && !customAsked ? matched.rrule : "custom";
  const showForm = selectValue === "custom" && parsed?.editable === true;

  const update = (next: Recurrence) => onChange(buildRrule(next, allDay));

  return (
    <div className="grid gap-1.5">
      <Label>Repeats</Label>
      <Select
        value={selectValue}
        disabled={disabled}
        onValueChange={(v) => {
          if (v === "custom") {
            setCustomAsked(true);
            update(parsed?.editable ? parsed : defaultRecurrence(start));
            return;
          }
          setCustomAsked(false);
          onChange(v === "none" ? "" : (v as string));
        }}
      >
        <SelectTrigger>
          <SelectValue>
            {(v: string) =>
              v === "none" ? "Does not repeat"
                : v === "custom" ? "Custom"
                  : presets.find((p) => p.rrule === v)?.label ?? "Custom"
            }
          </SelectValue>
        </SelectTrigger>
        <SelectContent>
          <SelectItem value="none">Does not repeat</SelectItem>
          {presets.map((p) => (
            <SelectItem key={p.rrule} value={p.rrule}>
              {p.label}
            </SelectItem>
          ))}
          <SelectItem value="custom">Custom…</SelectItem>
        </SelectContent>
      </Select>

      {showForm && parsed && (
        <CustomRule rule={parsed} start={start} disabled={disabled} onChange={update} />
      )}

      {parsed && (
        <p className="text-xs text-muted-foreground" data-testid="recurrence-summary">
          {describeRecurrence(parsed, start)}
          {!parsed.editable &&
            ". This rule has conditions the form cannot show; it is kept as it is unless you choose another."}
        </p>
      )}
      {value && !parsed && (
        <p className="text-xs text-muted-foreground">
          Repeats by a rule this editor cannot show ({value}); it is kept as it is unless you
          choose another.
        </p>
      )}
    </div>
  );
}

function CustomRule({
  rule, start, disabled, onChange,
}: {
  rule: Recurrence;
  start: Date;
  disabled?: boolean;
  onChange: (next: Recurrence) => void;
}) {
  const unit = UNITS.find((u) => u.freq === rule.freq)!;
  const startWeekday = weekdayOf(start);
  const nth = nthOfMonth(start);
  const monthlyOptions: { label: string; by: NonNullable<Recurrence["monthly"]> }[] = [
    { label: `On day ${start.getDate()}`, by: { kind: "monthday", day: start.getDate() } },
  ];
  if (nth <= 4) {
    monthlyOptions.push({
      label: `On the ${["first", "second", "third", "fourth"][nth - 1]} ${WEEKDAY_SHORT[startWeekday]}`,
      by: { kind: "weekday", nth, weekday: startWeekday },
    });
  }
  if (isLastOfMonth(start)) {
    monthlyOptions.push({
      label: `On the last ${WEEKDAY_SHORT[startWeekday]}`,
      by: { kind: "weekday", nth: -1, weekday: startWeekday },
    });
  }
  const monthlyCurrent = rule.monthly ?? { kind: "monthday", day: start.getDate() };
  const sameMonthly = (a: Recurrence["monthly"], b: Recurrence["monthly"]) =>
    JSON.stringify(a) === JSON.stringify(b);
  // A stored monthly rule for another day than the start's own is still
  // offered, so opening the form never changes what is saved.
  if (!monthlyOptions.some((o) => sameMonthly(o.by, monthlyCurrent))) {
    monthlyOptions.unshift({ label: "As set", by: monthlyCurrent });
  }

  const weekdays = rule.weekdays.length ? rule.weekdays : [startWeekday];
  const setEnd = (end: RecurrenceEnd) => onChange({ ...rule, end });

  return (
    <div className="grid gap-2.5 rounded-md border p-2.5" data-testid="recurrence-custom">
      <div className="flex items-center gap-2">
        <span className="text-sm text-muted-foreground">Every</span>
        <Input
          type="number"
          aria-label="Repeat every"
          min={1}
          max={999}
          className="h-8 w-16"
          disabled={disabled}
          value={rule.interval}
          onChange={(e) =>
            onChange({ ...rule, interval: Math.max(1, Math.min(999, Math.floor(Number(e.target.value)) || 1)) })
          }
        />
        <Select
          value={rule.freq}
          disabled={disabled}
          onValueChange={(v) =>
            onChange({ ...rule, freq: v as Freq, weekdays: [], monthly: null })
          }
        >
          <SelectTrigger className="h-8 w-28" aria-label="Repeat unit">
            <SelectValue>
              {(v: string) => {
                const u = UNITS.find((x) => x.freq === v);
                return u ? (rule.interval === 1 ? u.one : u.many) : v;
              }}
            </SelectValue>
          </SelectTrigger>
          <SelectContent>
            {UNITS.map((u) => (
              <SelectItem key={u.freq} value={u.freq}>
                {rule.interval === 1 ? u.one : u.many}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>

      {rule.freq === "WEEKLY" && (
        <div role="group" aria-label="On these weekdays" className="grid grid-cols-7 gap-1">
          {WEEKDAYS.map((w) => {
            const on = weekdays.includes(w);
            return (
              <button
                key={w}
                type="button"
                aria-pressed={on}
                disabled={disabled}
                className={cn(PILL, "px-0", on && PILL_ON)}
                onClick={() => {
                  const next = on ? weekdays.filter((x) => x !== w) : [...weekdays, w];
                  // At least one day: un-pressing the last one keeps it.
                  if (next.length === 0) return;
                  onChange({ ...rule, weekdays: WEEKDAYS.filter((x) => next.includes(x)) });
                }}
              >
                {WEEKDAY_SHORT[w]}
              </button>
            );
          })}
        </div>
      )}

      {rule.freq === "MONTHLY" && (
        <div role="radiogroup" aria-label="On which day" className="flex flex-wrap gap-1">
          {monthlyOptions.map((o) => {
            const on = sameMonthly(o.by, monthlyCurrent);
            return (
              <button
                key={o.label}
                type="button"
                role="radio"
                aria-checked={on}
                disabled={disabled}
                className={cn(PILL, on && PILL_ON)}
                onClick={() => onChange({ ...rule, monthly: o.by })}
              >
                {o.label}
              </button>
            );
          })}
        </div>
      )}

      <div className="grid gap-1.5">
        <span className="text-xs text-muted-foreground">Ends</span>
        <div role="radiogroup" aria-label="Ends" className="flex flex-wrap items-center gap-1">
          <button
            type="button"
            role="radio"
            aria-checked={rule.end.kind === "never"}
            disabled={disabled}
            className={cn(PILL, rule.end.kind === "never" && PILL_ON)}
            onClick={() => setEnd({ kind: "never" })}
          >
            Never
          </button>
          <button
            type="button"
            role="radio"
            aria-checked={rule.end.kind === "until"}
            disabled={disabled}
            className={cn(PILL, rule.end.kind === "until" && PILL_ON)}
            onClick={() => {
              if (rule.end.kind === "until") return;
              const inThreeMonths = new Date(start);
              inThreeMonths.setMonth(start.getMonth() + 3);
              setEnd({ kind: "until", date: localDay(inThreeMonths) });
            }}
          >
            On a day
          </button>
          <button
            type="button"
            role="radio"
            aria-checked={rule.end.kind === "count"}
            disabled={disabled}
            className={cn(PILL, rule.end.kind === "count" && PILL_ON)}
            onClick={() => rule.end.kind !== "count" && setEnd({ kind: "count", count: 10 })}
          >
            After a number of times
          </button>
        </div>
        {rule.end.kind === "until" && (
          <DateTimeField
            mode="date"
            value={wholeDayIso(rule.end.date)}
            disabled={disabled}
            onChange={(iso) => setEnd({ kind: "until", date: toWholeDayValue(iso) })}
          />
        )}
        {rule.end.kind === "count" && (
          <div className="flex items-center gap-2">
            <Input
              type="number"
              aria-label="Number of times"
              min={1}
              max={999}
              className="h-8 w-20"
              disabled={disabled}
              value={rule.end.count}
              onChange={(e) =>
                setEnd({ kind: "count", count: Math.max(1, Math.min(999, Math.floor(Number(e.target.value)) || 1)) })
              }
            />
            <span className="text-sm text-muted-foreground">times</span>
          </div>
        )}
      </div>
    </div>
  );
}

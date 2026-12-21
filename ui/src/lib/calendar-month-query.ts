/** The query parameters of one month chunk of `GET /calendar/events`. The
 * month is the browser's local one: `tz` makes the server window it on local
 * rather than UTC boundaries, the same month every view and the live-update
 * targeting (`calendar-sse-targets.ts`) group an event into. */
export function calendarMonthQuery(
  month: string, calendars?: string[],
): { month: string; calendars: string | undefined; tz: string } {
  return {
    month,
    calendars: calendars?.join(","),
    tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
  };
}

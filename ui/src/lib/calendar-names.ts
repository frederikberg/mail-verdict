import type { Calendar } from "@/types/api";

/** What a calendar is called in a list to choose from: its name, with its
 * account where another one there is called the same. */
export function calendarLabel(
  calendar: Pick<Calendar, "id" | "display_name" | "dav_account_name">,
  among: readonly Pick<Calendar, "id" | "display_name">[],
): string {
  const isShared = among.some((c) => c.id !== calendar.id && c.display_name === calendar.display_name);
  return isShared ? `${calendar.display_name} · ${calendar.dav_account_name}` : calendar.display_name;
}

/**
 * How a receipt's rows are shown. A turn's receipt holds one row per thing
 * changed, so filing 25 mails is 25 rows saying the same thing about a
 * different mail. Consecutive rows that say the same thing about one thing
 * each fold into one line ("Moved 25 mails to Newsletters") whose items
 * unfold on request, with one Undo for all of them. A failed row never
 * folds: each says what went wrong with its own thing.
 *
 * Rows say the same thing when their sentences match once the one quoted
 * name in each is taken out -- the server writes a mail's subject in
 * curly quotes, and a row carries the chip of the thing it names -- and
 * they came from the same call of the assistant's (`call_id`): two calls
 * that happen to say the same thing stay two lines. Rows of an older chat
 * carry no call id and fold by their sentences alone.
 */

import type { Chip, ReceiptRow } from "@/types/assistant";

export interface ReceiptLine {
  /** The rows the line stands for, in transcript order. */
  rows: ReceiptRow[];
  /** The line's sentence: a single row's own, or the folded one. */
  sentence: string;
}

const PLURAL: Record<string, string> = {
  mail: "mails",
  thread: "conversations",
  event: "events",
  contact: "contacts",
  order: "orders",
};

const QUOTED = /“[^”]*”/;

/** What a row says with its one quoted name taken out, and the kind of
 * thing named; null for a row that cannot fold. */
function shape(row: ReceiptRow): { key: string; template: string; kind: string } | null {
  if (row.status === "failed" || row.chips?.length !== 1) return null;
  const kind = row.chips[0].kind;
  if (!PLURAL[kind] || !QUOTED.test(row.sentence)) return null;
  const template = row.sentence.replace(QUOTED, "\u0000");
  return { key: `${row.call_id ?? ""}|${row.icon ?? ""}|${row.status}|${kind}|${template}`, template, kind };
}

export function receiptLines(rows: readonly ReceiptRow[]): ReceiptLine[] {
  const lines: ReceiptLine[] = [];
  let run: { key: string; template: string; kind: string; rows: ReceiptRow[] } | null = null;
  const end = () => {
    if (!run) return;
    lines.push(
      run.rows.length === 1
        ? { rows: run.rows, sentence: run.rows[0].sentence }
        : { rows: run.rows, sentence: run.template.replace("\u0000", `${run.rows.length} ${PLURAL[run.kind]}`) },
    );
    run = null;
  };
  for (const row of rows) {
    const s = shape(row);
    if (s && run && run.key === s.key) {
      run.rows.push(row);
      continue;
    }
    end();
    if (s) run = { ...s, rows: [row] };
    else lines.push({ rows: [row], sentence: row.sentence });
  }
  end();
  return lines;
}

/** The chips of every row of a line, for its unfolded list. */
export function lineChips(line: ReceiptLine): Chip[] {
  return line.rows.flatMap((row) => row.chips ?? []);
}

const SEND_WINDOW = /\s*\(can be taken back for (\d+) seconds?\)/;

/**
 * Until when a row's Undo can still work, in epoch milliseconds, or null
 * when nothing limits it: the row's `undo_until`, or for a send row
 * without one, the window its sentence names, counted from the row's time.
 */
export function undoDeadline(row: ReceiptRow): number | null {
  if (row.undo_until) return Date.parse(row.undo_until);
  if (row.icon !== "send") return null;
  const match = SEND_WINDOW.exec(row.sentence);
  return match ? new Date(row.at).getTime() + Number(match[1]) * 1000 : null;
}

/** The sentence as it reads once its undo window has passed. */
export function sentenceAfterWindow(sentence: string): string {
  return sentence.replace(SEND_WINDOW, "");
}

/**
 * What to tell the person when an Undo took back less than it was asked
 * to, from the receipt as the server returned it; null when all of it was
 * undone. The server leaves a row it could not take back as it was.
 */
export function undoShortfall(requested: readonly ReceiptRow[], after: readonly ReceiptRow[]): string | null {
  const undone = new Set(after.filter((r) => r.status === "undone").map((r) => r.id));
  const left = requested.filter((r) => !undone.has(r.id));
  if (left.length === 0) return null;
  if (left.every((r) => r.icon === "send")) return "Too late: it was already sent.";
  if (left.length < requested.length) {
    return `Undid ${requested.length - left.length} of ${requested.length}. The rest had changed since and stay as they are.`;
  }
  return requested.length === 1
    ? "Not undone: it had changed since and stays as it is."
    : "Not undone: they had changed since and stay as they are.";
}

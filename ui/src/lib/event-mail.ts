/**
 * Who a change to an event would mail, as the question before saving shows
 * it, and what a write's answer says was mailed. The server decides what
 * is really sent (`mailed` on the answer); the question only shows the
 * person what saving with mail means, so they can choose to save without.
 */

import type { EventMailed, RecurrenceScope } from "@/types/api";

export interface GuestDiff {
  added: string[];
  removed: string[];
  kept: string[];
}

/** The guest list before and after, compared as addresses compare
 * (case-insensitively); each keeps the spelling it was written with. */
export function guestDiff(before: string[], after: string[]): GuestDiff {
  const lower = (list: string[]) => new Set(list.map((a) => a.toLowerCase()));
  const was = lower(before);
  const is = lower(after);
  return {
    added: after.filter((a) => !was.has(a.toLowerCase())),
    removed: before.filter((a) => !is.has(a.toLowerCase())),
    kept: after.filter((a) => was.has(a.toLowerCase())),
  };
}

export function guestsChanged(diff: GuestDiff): boolean {
  return diff.added.length > 0 || diff.removed.length > 0;
}

/** Who would get which mail, when the person lets the change mail. */
export interface MailPlan {
  invite: string[];
  cancel: string[];
  update: string[];
}

export function plannedRecipients(plan: MailPlan): number {
  return plan.invite.length + plan.cancel.length + plan.update.length;
}

/** What saving an event the person organizes would mail: invitations to
 * the added guests, cancellations to the removed, an update to the rest --
 * the rest only when something they see changed. Null when it would mail
 * nobody, so no question is asked: an event someone else organizes, one
 * without guests, or a change of only the person's own side (reminders,
 * Busy/Free, which calendar holds it). */
export function planSaveMail(args: {
  organizes: boolean;
  before: string[];
  after: string[];
  changedForGuests: boolean;
}): MailPlan | null {
  if (!args.organizes) return null;
  const diff = guestDiff(args.before, args.after);
  const plan: MailPlan = guestsChanged(diff)
    ? { invite: diff.added, cancel: diff.removed, update: diff.kept }
    : { invite: [], cancel: [], update: args.changedForGuests ? diff.kept : [] };
  return plannedRecipients(plan) > 0 ? plan : null;
}

/** The guest fields of an edit: the whole list, only when it changed. */
export function attendeesField(before: string[], after: string[]): { email: string }[] | undefined {
  return guestsChanged(guestDiff(before, after)) ? after.map((email) => ({ email })) : undefined;
}

export function mailedCount(mailed: EventMailed | null | undefined): number {
  if (!mailed) return 0;
  return mailed.invited.length + mailed.updated.length + mailed.cancelled.length;
}

function guests(n: number): string {
  return `${n} guest${n === 1 ? "" : "s"}`;
}

function whom(list: string[]): string {
  return list.length === 1 ? list[0] : guests(list.length);
}

/** What a write's answer says it mailed, as one phrase for its toast, or
 * null when it mailed nobody. */
export function mailedPhrase(mailed: EventMailed | null | undefined): string | null {
  if (!mailed) return null;
  const kinds = [
    { list: mailed.invited, one: "invitation", sent: "Invitation" },
    { list: mailed.updated, one: "update", sent: "Update" },
    { list: mailed.cancelled, one: "cancellation", sent: "Cancellation" },
  ].filter((k) => k.list.length > 0);
  if (kinds.length === 0) return null;
  if (kinds.length === 1) {
    const [k] = kinds;
    return `${k.sent}${k.list.length === 1 ? "" : "s"} sent to ${whom(k.list)}`;
  }
  const parts = kinds.map((k) => `${k.list.length} ${k.one}${k.list.length === 1 ? "" : "s"}`);
  return `Mailed ${guests(mailedCount(mailed))}: ${parts.join(", ")}`;
}

/** The toast after a delete. A server that says whom it mailed answers
 * with `mailed`, and the toast names them; an older one answers 204 with
 * no body, and then only a choice not to mail is known for certain. */
export function deleteToast(
  answer: { mailed?: EventMailed | null } | undefined,
  chosenNotToMail: boolean,
): string {
  const notMailed = "Event deleted. Guests were not mailed.";
  if (answer?.mailed) {
    const phrase = mailedPhrase(answer.mailed);
    if (phrase) return `Event deleted. ${phrase}.`;
  }
  return chosenNotToMail ? notMailed : "Event deleted";
}

/** How a moved event's Undo puts it back, or null when it offers none.
 * A move that mailed anyone cannot be taken back by Undo: the guests were
 * told. One occurrence of a series that followed its series before the
 * move goes back by revert, which drops the exception the move created;
 * an occurrence that already differed (renamed or moved earlier) and a
 * single event or a whole series get their earlier times back, so nothing
 * else the earlier change held is lost. */
export function moveUndo(args: {
  scope: RecurrenceScope | undefined;
  wasException: boolean;
  mailed: EventMailed | null | undefined;
}): "revert" | "times" | null {
  if (mailedCount(args.mailed) > 0) return null;
  return args.scope === "this" && !args.wasException ? "revert" : "times";
}

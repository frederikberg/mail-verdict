/**
 * Web links inside plain text -- an event's location or description -- and
 * the one among them that joins a video meeting.
 */

// Stops at whitespace and angle brackets; trailing punctuation a sentence
// glues on is trimmed off afterwards.
const URL_PATTERN = /\bhttps?:\/\/[^\s<>"]+/gi;
const TRAILING = /[.,;:!?)\]'}]+$/;

export type TextPart = { text: string } | { url: string };

/** The text cut into plain runs and links, in order. */
export function splitLinks(text: string): TextPart[] {
  const parts: TextPart[] = [];
  let last = 0;
  for (const match of text.matchAll(URL_PATTERN)) {
    const url = match[0].replace(TRAILING, "");
    const start = match.index;
    if (start > last) parts.push({ text: text.slice(last, start) });
    parts.push({ url });
    last = start + url.length;
  }
  if (last < text.length) parts.push({ text: text.slice(last) });
  return parts;
}

const MEETING_HOSTS: { pattern: RegExp; label: string }[] = [
  { pattern: /(^|\.)meet\.google\.com$/, label: "Join Google Meet" },
  { pattern: /(^|\.)zoom\.us$/, label: "Join Zoom meeting" },
  { pattern: /(^|\.)teams\.(microsoft|live)\.com$/, label: "Join Teams meeting" },
  { pattern: /(^|\.)webex\.com$/, label: "Join Webex meeting" },
  { pattern: /(^|\.)meet\.jit\.si$/, label: "Join Jitsi meeting" },
  { pattern: /(^|\.)whereby\.com$/, label: "Join Whereby meeting" },
];

/** The first video-meeting link in the given texts, with the button label
 * naming its service; null when there is none. */
export function findMeetingLink(
  ...texts: (string | null | undefined)[]
): { url: string; label: string } | null {
  for (const text of texts) {
    if (!text) continue;
    for (const part of splitLinks(text)) {
      if (!("url" in part)) continue;
      let host: string;
      try {
        host = new URL(part.url).hostname.toLowerCase();
      } catch {
        continue;
      }
      const known = MEETING_HOSTS.find((h) => h.pattern.test(host));
      if (known) return { url: part.url, label: known.label };
    }
  }
  return null;
}

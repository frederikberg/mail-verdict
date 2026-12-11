/**
 * How a link is named next to its words: the host, then as much of the path
 * and query as tells two links to one site apart. Long ones lose their
 * middle, not their end -- the query at the end is what differs between
 * `/search?q=invoice` and `/search?q=refund`.
 */

const MAX_LENGTH = 56;
const HEAD = 30;

export function linkLabel(href: string): string {
  let url: URL;
  try {
    url = new URL(href);
  } catch {
    return href;
  }
  if (url.protocol === "mailto:") return url.pathname;
  const path = url.pathname === "/" ? "" : url.pathname.replace(/\/$/, "");
  let label = `${url.host}${path}${url.search}`;
  try {
    label = decodeURIComponent(label);
  } catch {
    // A stray % stays as written.
  }
  if (label.length <= MAX_LENGTH) return label;
  const tail = MAX_LENGTH - HEAD - 1;
  return `${label.slice(0, HEAD)}…${label.slice(-tail)}`;
}

/**
 * The assistant's text as restricted Markdown: paragraphs, headings read as
 * a bold line, bullet and numbered lists, emphasis, inline code, code
 * blocks, links and `[[chip:N]]` markers. The tree has no node for an image
 * and none for HTML, so neither can be drawn: an image's description stays
 * as text, and markup is text that React escapes. Nothing in it can make
 * the browser load anything.
 */

export type Inline =
  | { type: "text"; text: string }
  | { type: "strong"; children: Inline[] }
  | { type: "em"; children: Inline[] }
  | { type: "code"; text: string }
  /** `href` is null for an address that is not http(s) or mailto: the
   * words are drawn, no link. */
  | { type: "link"; href: string | null; children: Inline[] }
  | { type: "chip"; index: number }
  | { type: "break" };

export type Block =
  | { type: "paragraph"; children: Inline[] }
  | { type: "heading"; children: Inline[] }
  | { type: "list"; ordered: boolean; start: number; items: Inline[][] }
  | { type: "code"; text: string };

/** An address a link in the text may open. */
export function safeLinkHref(raw: string): string | null {
  const trimmed = raw.trim();
  try {
    const url = new URL(trimmed);
    if (url.protocol === "http:" || url.protocol === "https:" || url.protocol === "mailto:") return url.href;
  } catch {
    // Not an absolute address.
  }
  return null;
}

const BARE_URL = /^https?:\/\/[^\s<>"]+/;
const TRAILING_PUNCT = /[.,;:!?)\]'}]+$/;

/** The closing bracket of a `[...]` starting at `open`, nested brackets counted. */
function closingBracket(src: string, open: number): number {
  let depth = 0;
  for (let i = open; i < src.length; i++) {
    if (src[i] === "\\") {
      i++;
      continue;
    }
    if (src[i] === "[") depth++;
    else if (src[i] === "]") {
      depth--;
      if (depth === 0) return i;
    }
  }
  return -1;
}

/** `(url)` right after a `]`, its target and where it ends. */
function linkTarget(src: string, at: number): { url: string; end: number } | null {
  if (src[at] !== "(") return null;
  const close = src.indexOf(")", at);
  if (close < 0) return null;
  const inner = src.slice(at + 1, close).trim();
  // A title after the address ("url" "title") is dropped.
  const url = inner.split(/\s+/)[0] ?? "";
  return { url: url.replace(/^<|>$/g, ""), end: close + 1 };
}

function isWordChar(ch: string | undefined): boolean {
  return ch !== undefined && /[\p{L}\p{N}]/u.test(ch);
}

export function parseInline(src: string): Inline[] {
  const out: Inline[] = [];
  let text = "";
  const flush = () => {
    if (text) out.push({ type: "text", text });
    text = "";
  };
  let i = 0;
  while (i < src.length) {
    const ch = src[i];
    const rest = src.slice(i);

    if (ch === "\\" && i + 1 < src.length && /[\\`*_[\]()!#\-+.>]/.test(src[i + 1])) {
      text += src[i + 1];
      i += 2;
      continue;
    }
    if (ch === "\n") {
      flush();
      out.push({ type: "break" });
      i++;
      continue;
    }
    const chip = /^\[\[chip:(\d+)\]\]/.exec(rest);
    if (chip) {
      flush();
      out.push({ type: "chip", index: Number(chip[1]) });
      i += chip[0].length;
      continue;
    }
    if (ch === "`") {
      const close = src.indexOf("`", i + 1);
      if (close > i + 1) {
        flush();
        out.push({ type: "code", text: src.slice(i + 1, close) });
        i = close + 1;
        continue;
      }
    }
    if (ch === "!" && src[i + 1] === "[") {
      // An image: its description stays as words, the address is dropped.
      const close = closingBracket(src, i + 1);
      const target = close > 0 ? linkTarget(src, close + 1) : null;
      if (target) {
        text += src.slice(i + 2, close);
        i = target.end;
        continue;
      }
    }
    if (ch === "[") {
      const close = closingBracket(src, i);
      const target = close > 0 ? linkTarget(src, close + 1) : null;
      if (target) {
        flush();
        out.push({
          type: "link",
          href: safeLinkHref(target.url),
          children: parseInline(src.slice(i + 1, close)),
        });
        i = target.end;
        continue;
      }
    }
    if ((ch === "*" || ch === "_") && src[i + 1] === ch) {
      const marker = ch + ch;
      const close = src.indexOf(marker, i + 2);
      if (close > i + 2 && (ch === "*" || !isWordChar(src[close + 2]))) {
        flush();
        out.push({ type: "strong", children: parseInline(src.slice(i + 2, close)) });
        i = close + 2;
        continue;
      }
    }
    if ((ch === "*" || ch === "_") && src[i + 1] !== " " && src[i + 1] !== undefined) {
      // `_` only at a word's edge, so snake_case stays as written.
      const opens = ch === "*" || !isWordChar(src[i - 1]);
      let close = src.indexOf(ch, i + 1);
      while (close > 0 && src[close + 1] === ch) close = src.indexOf(ch, close + 2);
      if (opens && close > i + 1 && src[close - 1] !== " " && (ch === "*" || !isWordChar(src[close + 1]))) {
        flush();
        out.push({ type: "em", children: parseInline(src.slice(i + 1, close)) });
        i = close + 1;
        continue;
      }
    }
    if ((ch === "h" || ch === "H") && !isWordChar(src[i - 1])) {
      const bare = BARE_URL.exec(rest);
      if (bare) {
        const url = bare[0].replace(TRAILING_PUNCT, "");
        flush();
        out.push({ type: "link", href: safeLinkHref(url), children: [{ type: "text", text: url }] });
        i += url.length;
        continue;
      }
    }
    text += ch;
    i++;
  }
  flush();
  return out;
}

function inlineText(nodes: Inline[], chipLabel: (index: number) => string): string {
  return nodes
    .map((node) => {
      switch (node.type) {
        case "text":
        case "code":
          return node.text;
        case "break":
          return " ";
        case "chip":
          return chipLabel(node.index);
        default:
          return inlineText(node.children, chipLabel);
      }
    })
    .join("");
}

/**
 * The text as one plain line, for a place that shows no formatting (a chat
 * list's preview): emphasis, headings and list marks dropped, a link as its
 * words, a chip as its label. Without the chips, or for a marker cut off at
 * the end of a shortened text, a chip reads "…".
 */
export function plainText(src: string, chips?: readonly { label: string }[]): string {
  const whole = src.replace(/\[\[?(?:c(?:h(?:i(?:p(?::\d*\]?)?)?)?)?)?$/, "…");
  const label = (index: number) => chips?.[index]?.label ?? "…";
  return parseMarkdown(whole)
    .map((block) =>
      block.type === "code"
        ? block.text
        : block.type === "list"
          ? block.items.map((item) => inlineText(item, label)).join(", ")
          : inlineText(block.children, label),
    )
    .join(" ")
    // A bold run the shortening cut off before its closing mark.
    .replace(/\*\*|__/g, "")
    .replace(/\s+/g, " ")
    .trim();
}

const UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}";
const ID_MENTION = new RegExp(
  `\\s*[([]?(?:\`)?(?:[a-z_]*id[:= ]*)?${UUID}(?:\`)?[)\\]]?`,
  "gi",
);

/** The text without the ids written into it (a summary the model wrote for
 * itself names mails by id): they mean nothing to a person. */
export function withoutIds(text: string): string {
  return text.replace(ID_MENTION, "");
}

const BULLET = /^\s{0,3}[-*+]\s+(.*)$/;
const ORDERED = /^\s{0,3}(\d{1,9})[.)]\s+(.*)$/;
const HEADING = /^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$/;
const FENCE = /^\s{0,3}(```|~~~)/;
const RULE = /^\s{0,3}([-*_])(\s*\1){2,}\s*$/;

export function parseMarkdown(src: string): Block[] {
  const lines = src.replace(/\r\n?/g, "\n").split("\n");
  const blocks: Block[] = [];
  let paragraph: string[] = [];
  type ListAcc = { ordered: boolean; start: number; items: string[] };
  // Typed through a cast so the closures below, which set it, are not
  // narrowed away to its initial null.
  let list = null as ListAcc | null;

  const endParagraph = () => {
    if (paragraph.length > 0) blocks.push({ type: "paragraph", children: parseInline(paragraph.join("\n")) });
    paragraph = [];
  };
  const endList = () => {
    if (list) {
      blocks.push({
        type: "list",
        ordered: list.ordered,
        start: list.start,
        items: list.items.map((item) => parseInline(item)),
      });
    }
    list = null;
  };

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const fence = FENCE.exec(line);
    if (fence) {
      endParagraph();
      endList();
      const body: string[] = [];
      i++;
      while (i < lines.length && !lines[i].trimStart().startsWith(fence[1])) body.push(lines[i++]);
      blocks.push({ type: "code", text: body.join("\n") });
      continue;
    }
    if (line.trim() === "") {
      endParagraph();
      endList();
      continue;
    }
    if (RULE.test(line)) {
      endParagraph();
      endList();
      continue;
    }
    const heading = HEADING.exec(line);
    if (heading) {
      endParagraph();
      endList();
      blocks.push({ type: "heading", children: parseInline(heading[1]) });
      continue;
    }
    const bullet = BULLET.exec(line);
    const ordered = bullet ? null : ORDERED.exec(line);
    if (bullet || ordered) {
      endParagraph();
      const isOrdered = !!ordered;
      if (!list || list.ordered !== isOrdered) {
        endList();
        list = { ordered: isOrdered, start: ordered ? Number(ordered[1]) : 1, items: [] };
      }
      list.items.push(bullet ? bullet[1] : ordered![2]);
      continue;
    }
    if (list && /^\s{2,}\S/.test(line)) {
      // A continuation line of the last list item.
      list.items[list.items.length - 1] += `\n${line.trim()}`;
      continue;
    }
    endList();
    paragraph.push(line);
  }
  endParagraph();
  endList();
  return blocks;
}

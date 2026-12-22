"use client";

import { userLocalStorage } from "@/lib/user-storage";
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import DOMPurify from "dompurify";
import { Contrast } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useTheme } from "@/components/theme-provider";
import type { BodyAppearance } from "@/lib/mail-appearance";

interface EmailRendererProps {
  /** Sanitized HTML content from backend. */
  html?: string | null;
  /** The form `html` is in -- see lib/mail-appearance.ts. */
  appearance?: BodyAppearance;
  /** Plain text fallback. */
  plainText?: string | null;
  /** The reader's own choice of scheme for this adaptive body, from
   * useMessageScheme; null follows the theme. */
  schemeChoice?: Canvas | null;
  /** Highlights every occurrence of this text in the rendered message --
   * the reading pane's own in-message find, since the browser's own find
   * cannot reach content inside this component's shadow root. Absent or
   * blank clears any existing highlight. */
  searchQuery?: string;
  /** Which occurrence (0-indexed, in document order) carries the active
   * highlight and is scrolled into view; ignored without a searchQuery. */
  activeMatchIndex?: number;
  /** Called after (re)computing matches for searchQuery, with the total
   * found -- what a find bar's own "n of m" and step buttons need. */
  onMatchCountChange?: (count: number) => void;
}

/** A light or dark drawing of a message body. */
export type Canvas = "light" | "dark";

const COLOR_SCHEME_FEATURE_RE = /\(\s*prefers-color-scheme\s*:\s*(dark|light)\s*\)/gi;
// Media features whose answer never changes while a message is on screen,
// standing in for a colour-scheme query once the canvas has answered it.
const ALWAYS_MATCHING_FEATURE = "(min-width: 0px)";
const NEVER_MATCHING_FEATURE = "(max-width: 0px)";

function alignMediaList(media: MediaList, canvas: Canvas): void {
  const text = media.mediaText;
  if (!/prefers-color-scheme/i.test(text)) return;
  media.mediaText = text.replace(COLOR_SCHEME_FEATURE_RE, (_, scheme: string) =>
    scheme.toLowerCase() === canvas ? ALWAYS_MATCHING_FEATURE : NEVER_MATCHING_FEATURE,
  );
}

function alignRules(rules: CSSRuleList, canvas: Canvas): void {
  for (const rule of Array.from(rules)) {
    if (rule instanceof CSSMediaRule) alignMediaList(rule.media, canvas);
    if (rule instanceof CSSGroupingRule) alignRules(rule.cssRules, canvas);
  }
}

/**
 * Make a body as written answer its own `prefers-color-scheme` rules for the
 * white canvas it is drawn on rather than for the operating system.
 *
 * Only a plain body needs this: an adaptive one carries no colour-scheme
 * query (the server removed them). The media query inside a shadow root
 * reads the system's preference, so on a dark system a sender's dark rules
 * would switch on over white. Rewriting each query through the browser's
 * own parsed stylesheet, after it has resolved comments and escapes,
 * replaces only the colour-scheme feature and leaves the rest of the query
 * to mean what the sender wrote.
 */
function alignColorSchemeQueries(root: ShadowRoot, canvas: Canvas): void {
  for (const sheet of Array.from(root.styleSheets)) {
    alignMediaList(sheet.media, canvas);
    alignRules(sheet.cssRules, canvas);
  }
}

/** Per-message scheme choices, remembered across reopening the same
 * message. Keyed by message id rather than sender or globally: how a
 * message reads is a property of its own markup. Only a choice that differs
 * from what the theme would show is stored, so a message switched back
 * follows the theme again; the oldest entries go first past the cap. An
 * earlier key, written for a rendering that picked a canvas per message, is
 * removed rather than read: those choices were made against other output. */
const SCHEME_STORAGE_KEY = "mail-verdict:message-scheme";
const RETIRED_STORAGE_KEY = "mail-verdict:message-dark-mode";
const MAX_STORED_SCHEMES = 2000;

function readStoredSchemes(): Record<string, Canvas> {
  try {
    const raw = userLocalStorage().getItem(SCHEME_STORAGE_KEY);
    return raw ? (JSON.parse(raw) as Record<string, Canvas>) : {};
  } catch {
    return {};
  }
}

function writeStoredScheme(messageId: string, scheme: Canvas | null): void {
  try {
    const stored = readStoredSchemes();
    delete stored[messageId];
    if (scheme) stored[messageId] = scheme;
    const ids = Object.keys(stored);
    for (const id of ids.slice(0, Math.max(0, ids.length - MAX_STORED_SCHEMES))) delete stored[id];
    const storage = userLocalStorage();
    storage.setItem(SCHEME_STORAGE_KEY, JSON.stringify(stored));
    storage.removeItem(RETIRED_STORAGE_KEY);
  } catch {
    // Private browsing or a full quota loses the memory, not the switch.
  }
}

/** CSS injected into the Shadow DOM for email rendering.
 *
 * `canvas` draws a body as written, or plain text, on that canvas.
 * "adaptive" is for a body the server made adaptive: it brings its own
 * default colours, and the scheme comes from `--mv-flow` on the host --
 * the reader's choice set inline on the host element, otherwise
 * `--mv-theme` from the document (globals.css) -- so a theme change or the
 * switch recolours the body without rebuilding it.
 *
 * Exported for the compose editor's quoted-message node, which renders a
 * quoted or forwarded message's own HTML the same way -- isolated in a
 * shadow root, on the light canvas mail is always written against -- and
 * has no reason to keep a second copy of this ruleset. */
export function getEmailStyles(canvas: Canvas | "adaptive"): string {
  const adaptive = canvas === "adaptive";
  // A colour pair resolved by the scheme of wherever it sits, for an
  // adaptive body; a fixed colour for a body drawn on one canvas.
  const pick = (light: string, dark: string) =>
    adaptive ? `light-dark(${light}, ${dark})` : canvas === "dark" ? dark : light;
  const host = adaptive
    ? `--mv-flow: var(--mv-theme, light);
      color-scheme: var(--mv-flow);
      background: light-dark(#ffffff, #09090b);`
    : `color: ${pick("#18181b", "#e4e4e7")};
      background: ${pick("#ffffff", "#09090b")};`;
  // In an adaptive body these come from the server's own stylesheet. Paper
  // takes no backgrounds, so a print is always the original colours; the
  // important declaration beats a per-message choice set inline on the host.
  const contentColours = adaptive
    ? `
    @media print {
      :host {
        --mv-flow: light !important;
      }
    }`
    : `
    a {
      color: ${pick("#2563eb", "#60a5fa")};
    }
    blockquote {
      border-left-color: ${pick("#d4d4d8", "#3f3f46")};
      color: ${pick("#71717a", "#a1a1aa")};
    }
    pre {
      background: ${pick("#f4f4f5", "#18181b")};
    }
    hr {
      border-top-color: ${pick("#e4e4e7", "#27272a")};
    }`;
  return `
    :host {
      display: block;
      /* A shadow root isolates styles but does not create a containing
         block on its own, so position: fixed in a message would resolve
         against the viewport rather than this box -- covering the whole
         application regardless of what the server-side sanitizer catches.
         Layout containment makes the host itself that containing block,
         confining any such declaration to the message pane it belongs to. */
      contain: layout paint;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      font-size: 14px;
      line-height: 1.6;
      word-wrap: break-word;
      overflow-wrap: break-word;
      ${host}
    }
    img {
      /* max-width alone contains a wide image, but not a tall one: a
         square or portrait asset with no sizing of its own (common for a
         retina-exported logo, sized for print rather than a reading pane)
         still scales to the full container width, and at that width its
         height can dominate the whole pane before anything below it is
         visible. max-height on the same replaced element bounds the other
         axis the same way, and the browser applies both simultaneously
         while width/height stay auto -- no distortion, no cropping, just
         a hard ceiling on either dimension a sender left unconstrained. */
      max-width: 100%;
      max-height: 70vh;
      height: auto;
      object-fit: contain;
    }
    table {
      max-width: 100%;
      border-collapse: collapse;
    }
    td, th {
      padding: 4px 8px;
    }
    /* Width and style only: the colour is the canvas's (below) or, in an
       adaptive body, the server stylesheet's, which a shorthand here would
       override. */
    blockquote {
      border-left-width: 3px;
      border-left-style: solid;
      margin: 0.5em 0;
      padding: 0.25em 1em;
    }
    pre {
      padding: 8px 12px;
      border-radius: 4px;
      overflow-x: auto;
      font-size: 13px;
    }
    hr {
      border-style: none;
      border-top-style: solid;
      border-top-width: 1px;
      margin: 1em 0;
    }${contentColours}
    /* collapseQuotedReply below injects this pair around an incoming
       reply's own quoted original -- the composer already collapses its
       *outgoing* quote the same way, in quoted-message-node.ts. */
    .quoted-reply-toggle {
      display: inline-block;
      font-size: 0.75rem;
      color: ${pick("#2563eb", "#60a5fa")};
      text-decoration: underline;
      cursor: pointer;
      background: none;
      border: none;
      padding: 0;
      margin: 0.25em 0;
    }
    /* highlightSearchMatches below wraps every occurrence of the reading
       pane's own in-message find in one of these; the active one gets a
       stronger, more saturated fill so stepping between matches is
       visible even though every match already stands out from the body. */
    mark.search-match {
      background: ${pick("#fef08a", "#78350f")};
      color: inherit;
    }
    mark.search-match-active {
      background: #f97316;
      color: #1c1917;
      box-shadow: 0 0 0 2px ${pick("#c2410c", "#fdba74")};
    }
  `;
}

/** Class names real mail clients already give a reply's own quoted
 * original -- Gmail's, mirrored by several others including this
 * application's own composer (see quoted-message-node.ts), Thunderbird's,
 * Yahoo Mail's and ProtonMail's. Matched on the element itself or a
 * couple of ancestors, since a wrapper sometimes carries the class while
 * the blockquote inside it does not. Deliberately not a generic "quote"
 * match: an editorial pull-quote or callout a sender wrote on purpose
 * carries no such class, and collapsing it would be wrong. */
const REPLY_QUOTE_CLASS_RE = /\b(?:gmail_quote|moz-cite-prefix|yahoo_quoted|protonmail_quote)\b/i;
const REPLY_QUOTE_ANCESTOR_DEPTH = 2;

/** Whether a <blockquote> is a reply's quoted original rather than an
 * ordinary quotation the sender wrote on purpose.
 *
 * `type="cite"` is the one signal nearly every mail client agrees on --
 * Apple Mail, Thunderbird and this application's own composer all mark a
 * reply's quote this way, and nothing else legitimately would (the
 * sanitizer allowlists `type` on a blockquote for exactly this reading).
 * The class-name check below catches the messages that omit it.
 */
function isReplyQuoteBlockquote(blockquote: Element): boolean {
  if (blockquote.getAttribute("type")?.toLowerCase() === "cite") return true;
  let node: Element | null = blockquote;
  for (let depth = 0; node && depth <= REPLY_QUOTE_ANCESTOR_DEPTH; depth += 1) {
    if (REPLY_QUOTE_CLASS_RE.test(node.className)) return true;
    node = node.parentElement;
  }
  return false;
}

/**
 * Collapse an incoming reply's own quoted original behind a toggle, the
 * same treatment the composer already gives an *outgoing* quote.
 *
 * Only the first blockquote in the message recognised by
 * isReplyQuoteBlockquote is touched -- a deeper, nested quote inside it
 * (a reply to a reply) is already inside what gets hidden, and a
 * qualifying blockquote that never appears leaves the message untouched.
 * The toggle button and the hidden wrapper are plain markup with no
 * behaviour of their own; wireQuotedReplyToggles below is what a click on
 * the button actually does, attached once this string is in the live DOM.
 */
function collapseQuotedReply(html: string): string {
  const doc = new DOMParser().parseFromString(html, "text/html");
  const blockquote = Array.from(doc.querySelectorAll("blockquote")).find(isReplyQuoteBlockquote);
  if (!blockquote) return html;

  const toggle = doc.createElement("button");
  toggle.type = "button";
  toggle.className = "quoted-reply-toggle";
  toggle.textContent = "Show quoted text";

  const body = doc.createElement("div");
  body.className = "quoted-reply-body";
  body.hidden = true;

  blockquote.replaceWith(body);
  body.append(blockquote);
  body.before(toggle);

  return doc.body.innerHTML;
}

/** Attached once collapseQuotedReply's markup is in the live shadow DOM --
 * flips the adjacent quote's visibility and relabels the button that was
 * clicked, mirroring quoted-message-node.ts's own applyCollapsed. */
function wireQuotedReplyToggles(root: ShadowRoot): void {
  for (const toggle of root.querySelectorAll<HTMLButtonElement>(".quoted-reply-toggle")) {
    const body = toggle.nextElementSibling;
    if (!(body instanceof HTMLElement) || !body.classList.contains("quoted-reply-body")) continue;
    toggle.onclick = () => {
      body.hidden = !body.hidden;
      toggle.textContent = body.hidden ? "Show quoted text" : "Hide quoted text";
    };
  }
}

const SEARCH_MATCH_CLASS = "search-match";
const SEARCH_MATCH_ACTIVE_CLASS = "search-match-active";

/** Undo highlightSearchMatches below, restoring plain text nodes.
 *
 * Run before every new search rather than only when a query is cleared --
 * otherwise a second search over content the first one already marked up
 * would nest a <mark> inside a <mark>, doubling the count on each retype.
 */
function clearSearchHighlights(root: ShadowRoot): void {
  for (const mark of Array.from(root.querySelectorAll(`mark.${SEARCH_MATCH_CLASS}`))) {
    const parent = mark.parentNode;
    if (!parent) continue;
    parent.replaceChild(document.createTextNode(mark.textContent ?? ""), mark);
    parent.normalize();
  }
}

/**
 * Wrap every occurrence of `query` in the rendered message in a `<mark>`,
 * case-insensitively, and return them in document order.
 *
 * A shadow root is opaque to the browser's own in-page find -- it never
 * looks inside one -- which is the entire reason this exists rather than
 * leaving ctrl+F to the browser. Walking text nodes directly (rather than
 * matching against innerHTML, which would count and cut across tag
 * boundaries) is what keeps a match from ever splitting inside a tag.
 */
function highlightSearchMatches(root: ShadowRoot, query: string): HTMLElement[] {
  clearSearchHighlights(root);
  const trimmed = query.trim();
  if (!trimmed) return [];
  const lowerQuery = trimmed.toLowerCase();

  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
    acceptNode: (node) => {
      const parentTag = node.parentElement?.tagName;
      return parentTag === "STYLE" || parentTag === "SCRIPT"
        ? NodeFilter.FILTER_REJECT
        : NodeFilter.FILTER_ACCEPT;
    },
  });
  const textNodes: Text[] = [];
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    textNodes.push(node as Text);
  }

  const marks: HTMLElement[] = [];
  for (const textNode of textNodes) {
    const text = textNode.textContent ?? "";
    const lowerText = text.toLowerCase();
    if (!lowerText.includes(lowerQuery)) continue;

    const fragment = document.createDocumentFragment();
    let start = 0;
    let index = lowerText.indexOf(lowerQuery);
    while (index !== -1) {
      if (index > start) fragment.append(document.createTextNode(text.slice(start, index)));
      const mark = document.createElement("mark");
      mark.className = SEARCH_MATCH_CLASS;
      mark.textContent = text.slice(index, index + trimmed.length);
      fragment.append(mark);
      marks.push(mark);
      start = index + trimmed.length;
      index = lowerText.indexOf(lowerQuery, start);
    }
    if (start < text.length) fragment.append(document.createTextNode(text.slice(start)));
    textNode.parentNode?.replaceChild(fragment, textNode);
  }
  return marks;
}

/** Escape every character that can change the meaning of markup.
 *
 * Quotes matter as much as angle brackets here: the linkifier below places a
 * matched URL inside an href attribute, so an unescaped quote closes that
 * attribute and everything after it is parsed as further attributes -- which
 * is an event handler if the sender wants one.
 */
export function escapeHtml(text: string): string {
  return text
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

/** Linkify URLs in already-escaped plain text. */
export function linkifyText(escaped: string): string {
  // Stops at a quote entity as well as whitespace, so a URL cannot swallow
  // the boundary of the attribute it is about to be placed in.
  const urlPattern = /(https?:\/\/(?:(?!&quot;|&#39;|&lt;|&gt;)[^\s<>"'])+)/g;
  return escaped.replace(
    urlPattern,
    '<a href="$1" target="_blank" rel="noopener noreferrer">$1</a>',
  );
}

/**
 * The scheme one adaptive message is drawn in, and the reader's switch for
 * it -- remembered per message.
 *
 * `scheme` is what shows: the reader's choice for this message, otherwise
 * dark when the theme is dark and darkens mail. `choice` is only the
 * reader's own, which is all the renderer needs: without one, the host
 * follows the theme through CSS, so the first paint is already right.
 */
export function useMessageScheme(messageId: string): {
  scheme: Canvas;
  themeScheme: Canvas;
  choice: Canvas | null;
  toggleScheme: () => void;
} {
  const { resolvedTheme, darkensMail } = useTheme();
  const themeScheme: Canvas = resolvedTheme === "dark" && darkensMail ? "dark" : "light";
  // Read before paint: a remembered choice would otherwise show the theme's
  // scheme for a frame and then switch.
  const [choice, setChoice] = useState<Canvas | null>(null);
  useLayoutEffect(() => {
    setChoice(readStoredSchemes()[messageId] ?? null);
  }, [messageId]);

  const scheme = choice ?? themeScheme;
  const toggleScheme = useCallback(() => {
    const next: Canvas = scheme === "dark" ? "light" : "dark";
    const stored = next === themeScheme ? null : next;
    setChoice(stored);
    writeStoredScheme(messageId, stored);
  }, [scheme, themeScheme, messageId]);

  return { scheme, themeScheme, choice, toggleScheme };
}

/** The per-message switch between a mail's original colours and its dark
 * drawing, named for what pressing it does. The icon is the same in both
 * states, so it never reads as the current state or as the app's own theme
 * switch; the label carries the action. Sized like the reading pane's
 * toolbar icons, and a finger's width on a touch screen. Offered for
 * adaptive bodies in either theme; a body as written is always drawn on
 * white, and plain text follows the theme. */
export function MessageSchemeToggle({
  scheme,
  onToggle,
}: {
  scheme: Canvas;
  onToggle: () => void;
}) {
  const label = scheme === "dark" ? "Show original colours" : "Show in dark";
  return (
    <Button
      variant="ghost"
      size="icon"
      className="size-7 text-muted-foreground pointer-coarse:size-10"
      onClick={(e) => {
        e.stopPropagation();
        onToggle();
      }}
      title={label}
      aria-label={label}
    >
      <Contrast className="size-4" />
    </Button>
  );
}

/** Where the switch would be, for an HTML mail the server answered as
 * written although the dark drawing was asked for (too large or too costly to adapt):
 * says in words why this one mail is white in the dark theme. Not a
 * control. */
export function MessageSchemeUnavailable() {
  return (
    <span
      className="inline-flex items-center gap-1 text-muted-foreground"
      title="This mail is too large or too complex to be drawn in dark, so it keeps its original colours"
    >
      <Contrast className="size-3.5 opacity-50" aria-hidden />
      Can&apos;t be shown in dark
    </span>
  );
}

/**
 * Renders email HTML content in an isolated Shadow DOM.
 *
 * Uses Shadow DOM for complete CSS isolation (same approach as mail0).
 * Falls back to linkified plain text when no HTML is available.
 */
export function EmailRenderer({
  html,
  appearance,
  plainText,
  schemeChoice,
  searchQuery,
  activeMatchIndex,
  onMatchCountChange,
}: EmailRendererProps) {
  const hostRef = useRef<HTMLDivElement>(null);
  const shadowRootRef = useRef<ShadowRoot | null>(null);
  const searchMatchesRef = useRef<HTMLElement[]>([]);
  const [hoveredHref, setHoveredHref] = useState<string | null>(null);
  const { resolvedTheme } = useTheme();
  const adaptive = Boolean(html) && appearance === "adaptive";
  // What the body is drawn on: a body as written always on white, plain
  // text with the theme, an adaptive body by CSS (so a theme change does
  // not rebuild it and keeps find highlights).
  const drawing: Canvas | "adaptive" = adaptive ? "adaptive" : html ? "light" : resolvedTheme;

  // The reader's choice for an adaptive body, on the host so it wins over
  // the theme's --mv-flow; applied before paint.
  useLayoutEffect(() => {
    const host = hostRef.current;
    if (!host) return;
    if (adaptive && schemeChoice) host.style.setProperty("--mv-flow", schemeChoice);
    else host.style.removeProperty("--mv-flow");
  }, [adaptive, schemeChoice]);

  // Attach Shadow DOM once
  useEffect(() => {
    if (!hostRef.current || shadowRootRef.current) return;
    shadowRootRef.current = hostRef.current.attachShadow({ mode: "open" });
  }, []);

  // Render content into Shadow DOM
  useEffect(() => {
    if (!shadowRootRef.current) return;

    let content: string;

    if (html) {
      // Client-side sanitization as defense-in-depth (backend uses nh3)
      const processedHtml = DOMPurify.sanitize(html, {
        ALLOW_UNKNOWN_PROTOCOLS: false,
        // Without this, a message whose *first* content is its own <style>
        // block -- an ordinary shape for a template that opens with its
        // dark-mode rules before any visible markup -- has that block
        // silently dropped: DOMPurify parses the dirty string with the
        // browser's own HTML parser and returns only doc.body, and the
        // HTML parsing algorithm inserts a <style> encountered before any
        // other body content into <head> rather than <body>. FORCE_BODY
        // prepends a throwaway element first, so the parser is already in
        // "in body" by the time it reaches the message's own <style> tag,
        // and the tag allowlist below strips the throwaway element back out.
        FORCE_BODY: true,
        ALLOWED_TAGS: [
          "a", "abbr", "address", "article", "b", "blockquote", "br",
          "caption", "center", "cite", "code", "col", "colgroup", "dd",
          "del", "details", "dfn", "div", "dl", "dt", "em", "figcaption",
          "figure", "font", "footer", "h1", "h2", "h3", "h4", "h5", "h6",
          "header", "hr", "i", "img", "ins", "kbd", "li", "main", "mark",
          "nav", "ol", "p", "pre", "q", "s", "section", "small", "span",
          // style is here for the same reason it is in the backend's own
          // allowlist -- a message's own sanitised stylesheet, and in an
          // adaptive body the server's default colours and the rules its
          // legacy colour attributes became.
          "strong", "style", "sub", "summary", "sup", "table", "tbody", "td",
          "tfoot", "th", "thead", "tr", "u", "ul", "wbr",
        ],
        ALLOWED_ATTR: [
          // background only ever arrives as an http(s) URL the server
          // restored for an allowlisted sender -- anyone else's is parked
          // under a data-x-bg attribute this list does not name.
          "align", "alt", "background", "bgcolor", "border", "cellpadding", "cellspacing", "class",
          "color", "colspan", "dir", "face", "height", "href", "hspace",
          "id", "lang", "media", "role", "rowspan", "size", "src", "style",
          "summary", "target", "title", "type", "valign", "vspace", "width",
        ],
      });

      content = collapseQuotedReply(processedHtml);
    } else if (plainText) {
      // Render plain text with preserved whitespace and linkified URLs
      // Sanitized like the HTML path rather than trusted for being "just
      // text": everything here is still assigned through innerHTML, so an
      // escaping mistake in the linkifier would be an injection rather than
      // a rendering glitch.
      const linked = linkifyText(escapeHtml(plainText));
      content = DOMPurify.sanitize(
        `<pre style="white-space: pre-wrap; font-family: inherit; margin: 0;">${linked}</pre>`,
        {
          ALLOW_UNKNOWN_PROTOCOLS: false,
          ALLOWED_TAGS: ["pre", "a", "br"],
          ALLOWED_ATTR: ["href", "target", "rel", "style"],
        },
      );
    } else {
      content = '<p style="color: #71717a; font-style: italic;">No content available</p>';
    }

    shadowRootRef.current.innerHTML = `<style>${getEmailStyles(drawing)}</style>${content}`;
    if (drawing === "light") alignColorSchemeQueries(shadowRootRef.current, "light");
  }, [html, plainText, drawing]);

  // Handle link clicks to open in new tab
  useEffect(() => {
    if (!shadowRootRef.current) return;
    const root = shadowRootRef.current;

    const handleClick = (e: Event) => {
      const target = e.target as HTMLElement;
      const anchor = target.closest("a");
      if (anchor) {
        e.preventDefault();
        const href = anchor.getAttribute("href");
        if (
          href &&
          (href.startsWith("http://") || href.startsWith("https://"))
        ) {
          window.open(href, "_blank", "noopener,noreferrer");
        } else if (href && href.startsWith("mailto:")) {
          window.location.href = href;
        } else if (href && href.startsWith("#") && href.length > 1) {
          // An in-page id cannot collide with anything of this
          // application's own inside an isolated shadow root, so a long
          // newsletter's own table of contents can jump to its own
          // heading -- scoped to this root rather than
          // document.getElementById, which would never find it and
          // could only ever match something outside the message.
          root.getElementById(href.slice(1))?.scrollIntoView({
            behavior: "smooth",
            block: "start",
          });
        }
      }
    };

    const handleImageError = (e: Event) => {
      const target = e.target as HTMLImageElement;
      if (target.tagName === "IMG") {
        target.style.display = "none";
      }
    };

    // Where a link leads is shown the way a browser's own status bar shows
    // it -- which never happens by itself here: the content sits in a shadow
    // root, and an installed application has no status bar at all.
    const showLinkTarget = (e: Event) => {
      const anchor = (e.target as Element).closest?.("a[href]");
      setHoveredHref(anchor?.getAttribute("href") ?? null);
    };
    const hideLinkTarget = (e: Event) => {
      const next = (e as MouseEvent | FocusEvent).relatedTarget as Node | null;
      if (!next || !root.contains(next)) setHoveredHref(null);
    };

    root.addEventListener("click", handleClick);
    root.addEventListener("error", handleImageError, true);
    root.addEventListener("mouseover", showLinkTarget);
    root.addEventListener("mouseout", hideLinkTarget);
    root.addEventListener("focusin", showLinkTarget);
    root.addEventListener("focusout", hideLinkTarget);
    wireQuotedReplyToggles(root);

    return () => {
      root.removeEventListener("click", handleClick);
      root.removeEventListener("error", handleImageError, true);
      root.removeEventListener("mouseover", showLinkTarget);
      root.removeEventListener("mouseout", hideLinkTarget);
      root.removeEventListener("focusin", showLinkTarget);
      root.removeEventListener("focusout", hideLinkTarget);
      setHoveredHref(null);
    };
  }, [html, plainText]);

  // Recompute the find highlight. Depends on html/plainText/drawing as well
  // as searchQuery because the content-render effect above rebuilds
  // shadowRoot.innerHTML on any of those and would otherwise wipe out
  // marks this effect isn't re-running to replace.
  useEffect(() => {
    if (!shadowRootRef.current) return;
    const root = shadowRootRef.current;
    const marks = searchQuery ? highlightSearchMatches(root, searchQuery) : [];
    if (!searchQuery) clearSearchHighlights(root);
    searchMatchesRef.current = marks;
    onMatchCountChange?.(marks.length);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [searchQuery, html, plainText, drawing]);

  // Move the active highlight without recomputing every match -- stepping
  // between them is one class toggle plus a scroll, not a re-search. Also
  // depends on whatever the highlighting effect above depends on: within
  // one commit React runs effects in declaration order, so by the time
  // this one reads searchMatchesRef the effect above has already
  // refreshed it for the new query -- without that, a fresh search leaves
  // its first match with no active highlight until activeMatchIndex next
  // changes on its own.
  useEffect(() => {
    const marks = searchMatchesRef.current;
    marks.forEach((mark, index) => {
      mark.classList.toggle(SEARCH_MATCH_ACTIVE_CLASS, index === activeMatchIndex);
    });
    if (activeMatchIndex != null) {
      marks[activeMatchIndex]?.scrollIntoView({ block: "center", behavior: "smooth" });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeMatchIndex, searchQuery, html, plainText, drawing]);

  return (
    <div className="flex flex-col">
      {/* The blocked-images notice a reader actually sees is ImageBanner,
          driven by the server's own has_blocked_images -- this component
          never decides that itself. */}
      <div
        ref={hostRef}
        data-testid="email-body"
        className="min-h-0 flex-1 overflow-auto px-4 py-2"
      />
      {hoveredHref &&
        createPortal(
          <div
            data-testid="link-status"
            className="pointer-events-none fixed bottom-2 left-2 z-50 max-w-[min(48rem,80vw)] truncate rounded-md border bg-popover px-2 py-1 text-xs text-popover-foreground shadow-md"
          >
            {hoveredHref}
          </div>,
          document.body,
        )}
    </div>
  );
}

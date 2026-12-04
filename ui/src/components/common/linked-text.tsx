"use client";

import { splitLinks } from "@/lib/links";

/** Plain text with its web links clickable, opening in a new tab. Rendered
 * as text nodes and anchors, never as HTML. */
export function LinkedText({ text, className }: { text: string; className?: string }) {
  return (
    <span className={className}>
      {splitLinks(text).map((part, i) =>
        "url" in part ? (
          <a
            key={i}
            href={part.url}
            target="_blank"
            rel="noopener noreferrer"
            className="break-all text-primary underline underline-offset-2"
          >
            {part.url}
          </a>
        ) : (
          <span key={i}>{part.text}</span>
        ),
      )}
    </span>
  );
}

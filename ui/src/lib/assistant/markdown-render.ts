/**
 * The parsed text as React elements. Every string reaches the page as a
 * React text child, which React escapes, and the only elements created are
 * the ones written out below -- no image, no iframe, no raw HTML -- so what
 * the model wrote cannot load anything from another server. Chips and links
 * are drawn by the caller's components.
 */

import { createElement, Fragment, type ReactNode } from "react";

import { parseMarkdown, type Block, type Inline } from "@/lib/assistant/markdown";

export interface MarkdownRenderers {
  /** The chip `[[chip:N]]` stands for; null when there is none at N. */
  chip: (index: number, key: string) => ReactNode;
  /** A link to an http(s) or mailto address. */
  link: (href: string, children: ReactNode, key: string) => ReactNode;
}

function inlines(nodes: Inline[], r: MarkdownRenderers, prefix: string): ReactNode[] {
  return nodes.map((node, i) => {
    const key = `${prefix}.${i}`;
    switch (node.type) {
      case "text":
        return createElement(Fragment, { key }, node.text);
      case "break":
        return createElement("br", { key });
      case "strong":
        return createElement("strong", { key }, ...inlines(node.children, r, key));
      case "em":
        return createElement("em", { key }, ...inlines(node.children, r, key));
      case "code":
        return createElement("code", { key, className: "rounded bg-muted px-1 py-0.5 font-mono text-[0.9em]" }, node.text);
      case "link": {
        const children = inlines(node.children, r, key);
        return node.href
          ? r.link(node.href, createElement(Fragment, null, ...children), key)
          : createElement(Fragment, { key }, ...children);
      }
      case "chip":
        return createElement(Fragment, { key }, r.chip(node.index, key));
    }
  });
}

function block(node: Block, r: MarkdownRenderers, key: string): ReactNode {
  switch (node.type) {
    case "paragraph":
      return createElement("p", { key }, ...inlines(node.children, r, key));
    case "heading":
      return createElement("p", { key, className: "font-semibold" }, ...inlines(node.children, r, key));
    case "code":
      return createElement(
        "pre",
        { key, className: "overflow-x-auto rounded-md bg-muted p-2 font-mono text-xs" },
        node.text,
      );
    case "list":
      return createElement(
        node.ordered ? "ol" : "ul",
        {
          key,
          start: node.ordered && node.start !== 1 ? node.start : undefined,
          className: node.ordered ? "list-decimal pl-5" : "list-disc pl-5",
        },
        ...node.items.map((item, i) => createElement("li", { key: `${key}.${i}` }, ...inlines(item, r, `${key}.${i}`))),
      );
  }
}

export function renderMarkdown(text: string, renderers: MarkdownRenderers): ReactNode[] {
  return parseMarkdown(text).map((node, i) => block(node, renderers, `b${i}`));
}

/** The chip indices the text places inline, so the rest can be listed
 * under it. */
export function inlineChipIndices(text: string): Set<number> {
  const found = new Set<number>();
  for (const match of text.matchAll(/\[\[chip:(\d+)\]\]/g)) found.add(Number(match[1]));
  return found;
}

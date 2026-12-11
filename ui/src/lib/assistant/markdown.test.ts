import { test } from "node:test";
import assert from "node:assert/strict";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";

import { parseInline, parseMarkdown, plainText, withoutIds } from "./markdown.ts";
import { renderMarkdown } from "./markdown-render.ts";
import { chipAction, safeWebUrl } from "./chips.ts";
import { eventChip, mailChip } from "./fixtures.ts";

function html(text: string): string {
  const nodes = renderMarkdown(text, {
    chip: (index, key) => createElement("span", { key, "data-chip": index }),
    link: (href, children, key) => createElement("a", { key, href }, children),
  });
  return renderToStaticMarkup(createElement("div", null, ...nodes));
}

test("an image never becomes an image: its description stays as text", () => {
  const out = html("Look: ![the flyer](https://tracker.example/pixel.png?u=1) here");
  assert.doesNotMatch(out, /<img/i);
  assert.doesNotMatch(out, /tracker\.example/);
  assert.match(out, /the flyer/);
});

test("raw HTML is text, never markup", () => {
  const out = html('<img src="https://x.example/a.png"> <script>alert(1)</script> <iframe src="https://x.example">');
  assert.doesNotMatch(out, /<img|<script|<iframe/i);
  assert.match(out, /&lt;img/);
});

test("a reference-style or nested image is no image either", () => {
  const out = html("[![badge](https://x.example/b.svg)](https://x.example)");
  assert.doesNotMatch(out, /<img/i);
});

test("links keep only http, https and mailto", () => {
  assert.match(html("[site](https://example.org/a)"), /href="https:\/\/example.org\/a"/);
  assert.match(html("[mail](mailto:a@example.org)"), /href="mailto:a@example.org"/);
  const js = html("[click](javascript:alert(1))");
  assert.doesNotMatch(js, /href=/);
  assert.match(js, /click/);
  assert.doesNotMatch(html("[x](data:text/html,hi)"), /href=/);
});

test("a bare address becomes a link without its trailing full stop", () => {
  assert.match(html("See https://example.org/page."), /href="https:\/\/example.org\/page"/);
});

test("chip markers are drawn in place", () => {
  assert.deepEqual(parseInline("Moved [[chip:0]] and [[chip:12]]."), [
    { type: "text", text: "Moved " },
    { type: "chip", index: 0 },
    { type: "text", text: " and " },
    { type: "chip", index: 12 },
    { type: "text", text: "." },
  ]);
  assert.match(html("Moved [[chip:1]]"), /data-chip="1"/);
});

test("emphasis, code and lists", () => {
  assert.match(html("**bold** and *it* and `code`"), /<strong>bold<\/strong> and <em>it<\/em> and <code[^>]*>code<\/code>/);
  assert.equal(html("snake_case_name").includes("<em>"), false);
  const blocks = parseMarkdown("Two mails:\n\n- one\n- two\n\n1. first\n2. second");
  assert.deepEqual(blocks.map((b) => b.type), ["paragraph", "list", "list"]);
  assert.match(html("3. third\n4. fourth"), /<ol start="3"/);
});

test("a heading reads as a bold line, not a page heading", () => {
  const out = html("## Today");
  assert.doesNotMatch(out, /<h\d/);
  assert.match(out, /font-semibold[^>]*>Today/);
});

test("a chip opens beside the chat, outside it, or nowhere", () => {
  assert.equal(chipAction(mailChip).type, "preview");
  assert.equal(chipAction(eventChip).type, "preview");
  assert.deepEqual(chipAction({ kind: "secret", id: "password", label: "password" }), { type: "secret", name: "password" });
  assert.equal(chipAction({ ...mailChip, missing: true }).type, "none");
  assert.equal(chipAction({ kind: "hologram", id: "x", label: "Something new" }).type, "none");
  assert.equal(chipAction({ kind: "link", id: "", label: "x", url: "javascript:alert(1)" }).type, "none");
  assert.deepEqual(chipAction({ kind: "link", id: "", label: "x", url: "https://example.org" }), {
    type: "link",
    url: "https://example.org/",
  });
  assert.equal(safeWebUrl("mailto:a@b.c"), null);
});

test("a plain line shows chips by their label and none of the markup", () => {
  assert.equal(
    plainText("I added [[chip:0]] to **your** rules:\n\n- one\n- [two](https://x.org)", [{ label: "Bike service" }]),
    "I added Bike service to your rules: one, two",
  );
  // A preview is cut short by the server and carries no chips.
  assert.equal(plainText("I added [[chip:0]] to **Trailhead Out"), "I added … to Trailhead Out");
  assert.equal(plainText("Filed it under [[chi"), "Filed it under …");
});

test("ids written into a summary are taken out", () => {
  assert.equal(
    withoutIds("Asked about the invoice (id 3f2b8c1e-1a2b-4c3d-8e9f-0a1b2c3d4e5f) from Lena."),
    "Asked about the invoice from Lena.",
  );
});

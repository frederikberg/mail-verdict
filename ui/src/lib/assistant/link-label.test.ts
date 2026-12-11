import { test } from "node:test";
import assert from "node:assert/strict";

import { linkLabel } from "./link-label.ts";

test("two links to one site read differently", () => {
  assert.notEqual(linkLabel("https://example.org/search?q=invoice"), linkLabel("https://example.org/search?q=refund"));
  assert.notEqual(linkLabel("https://example.org/orders/4411"), linkLabel("https://example.org/orders/4412"));
});

test("a long link loses its middle and keeps its host and its end", () => {
  const label = linkLabel(`https://example.org/${"a/".repeat(40)}?id=98765`);
  assert.ok(label.startsWith("example.org/"));
  assert.ok(label.endsWith("?id=98765"));
  assert.ok(label.length < 80);
});

test("a bare site is its host, and something that is no link stays as written", () => {
  assert.equal(linkLabel("https://example.org/"), "example.org");
  assert.equal(linkLabel("not a link"), "not a link");
});

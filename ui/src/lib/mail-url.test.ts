import { test } from "node:test";
import assert from "node:assert/strict";
import { buildMailUrl, unifiedFolderOf } from "./mail-url.ts";

const nothing = {
  accountId: null, isUnified: false, unifiedFolder: null, folderId: null, messageId: null,
};

test("a unified view's name stays out of what the browser sends, and is read back", () => {
  const name = "Taxes & travel = 50% #1";
  const url = new URL(
    buildMailUrl({ ...nothing, isUnified: true, unifiedFolder: name, messageId: "m" }), "http://x",
  );
  assert.equal(url.search, "?account=unified&message=m");
  assert.equal(unifiedFolderOf(url.hash), name);
});

test("an account's folder is named by its id", () => {
  assert.equal(
    buildMailUrl({ ...nothing, accountId: "a", folderId: "f" }), "/?account=a&folder=f",
  );
});

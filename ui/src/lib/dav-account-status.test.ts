import { test } from "node:test";
import assert from "node:assert/strict";
import { davCardStatus } from "./dav-account-status.ts";
import type { DavAccountResponse, DavStateProblem } from "../types/api.ts";

function account(over: Partial<DavAccountResponse> & { synced?: boolean } = {}): DavAccountResponse {
  const { synced = false, ...rest } = over;
  return {
    id: "a",
    name: "Nextcloud",
    discovery_url: "https://cloud.example.com",
    username: "me",
    is_active: true,
    state: "active",
    state_error: null,
    state_problem: null,
    last_polled_at: null,
    collections: [
      {
        id: "c", kind: "calendar", display_name: "Personal", sync_tier: null,
        initial_sync_done: synced, total_count: 3, backfill_total: null, last_synced_at: null,
      },
    ],
    created_at: "2026-12-01T00:00:00Z",
    updated_at: "2026-12-01T00:00:00Z",
    ...rest,
  };
}

function failing(problem: DavStateProblem, error: string, synced = false) {
  return davCardStatus(account({ state: "error", state_error: error, state_problem: problem, synced }));
}

test("a healthy server says nothing and offers nothing", () => {
  const s = davCardStatus(account({ synced: true }));
  assert.equal(s.sentence, null);
  assert.equal(s.action, null);
});

test("only a password problem offers Change password; every other error offers Sync now", () => {
  assert.equal(failing("sign_in_refused", "401 Unauthorized").action, "change_password");
  assert.equal(failing("account_not_found", "Could not discover current-user-principal").action, "change_password");
  assert.equal(failing("unreachable", "fetch failed").action, "sync_now");
  assert.equal(failing("unknown", "500 Internal Server Error").action, "sync_now");
});

test("a server that never connected also names a wrong address; one that synced before does not", () => {
  assert.notEqual(failing("account_not_found", "x").hint, null);
  assert.equal(failing("account_not_found", "x", true).hint, null);
  assert.equal(failing("account_not_found", "x", true).retrying, true);
});

test("a password problem needs the person even on a server that synced before; an outage does not", () => {
  assert.equal(failing("sign_in_refused", "401", true).tone, "error");
  assert.equal(failing("account_not_found", "x", true).tone, "error");
  assert.equal(failing("unreachable", "fetch failed", true).tone, "quiet");
  assert.equal(failing("unreachable", "fetch failed").tone, "error");
});

test("an unknown error shows the server's own words, never a guessed cause", () => {
  assert.match(failing("unknown", "500 Internal Server Error").sentence ?? "", /500 Internal Server Error/);
  assert.match(failing("unknown", "500 Internal Server Error", true).sentence ?? "", /500 Internal Server Error/);
  assert.notEqual(failing("unknown", "  ").sentence, null);
});

test("a paused server shows no error and no action, whatever state it was left in", () => {
  const s = davCardStatus(account({ is_active: false, state: "error", state_problem: "unreachable", state_error: "fetch failed" }));
  assert.equal(s.badge.label, "Paused");
  assert.equal(s.sentence, null);
  assert.equal(s.action, null);
});

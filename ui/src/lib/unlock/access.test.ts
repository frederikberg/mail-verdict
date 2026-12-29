import { afterEach, beforeEach, mock, test } from "node:test";
import assert from "node:assert/strict";
import { fetchWithAccess, lookAfterAccess, onShutOut, openFor } from "./access.ts";

const ME = "user-1";

type Answer = [status: number, body: unknown, type?: string];

/** A server that answers each path with the next of its answers, the last one
 * for good, and remembers what was asked. */
class Server {
  asked: string[] = [];
  bodies: Record<string, unknown[]> = {};
  answers: Record<string, Answer[]> = {};
  down = false;

  fetch = async (url: string, init: RequestInit = {}): Promise<Response> => {
    const path = `${init.method ?? "GET"} ${url}`;
    this.asked.push(path);
    (this.bodies[path] ??= []).push(init.body);
    if (this.down) throw new TypeError("network");
    const queue = this.answers[path] ?? [[404, {}]];
    const [status, body, type = "application/json"] = queue.length > 1 ? queue.shift()! : queue[0];
    return new Response(JSON.stringify(body), { status, headers: { "content-type": type } });
  };

  count(path: string): number {
    return this.asked.filter((asked) => asked === path).length;
  }
}

const UNLOCK = "POST /api/unlock";
const STATE = "GET /api/unlock/state";
const locked: Answer = [423, { detail: "locked" }];
const opened: Answer = [200, { unlocked: [ME], sessions: [] }];

let server: Server;

beforeEach(() => {
  // Every pause of the module is over at once; each test starts an hour later,
  // so that nothing remembered from the one before counts.
  mock.timers.enable({ apis: ["Date"], now: Date.now() + 3_600_000 * (clock++) });
  mock.method(globalThis, "setTimeout", (work: () => void, ms: number) => {
    if (ms < 30_000) queueMicrotask(() => { mock.timers.tick(ms); work(); });
    return 0;
  });
  server = new Server();
  server.answers[STATE] = [[200, { user_id: ME, locked: true, locked_since: null }]];
  mock.method(globalThis, "fetch", server.fetch);
  openFor(ME);
});
let clock = 1;

afterEach(() => mock.reset());

test("a request a locked server refused is sent again once this browser unlocked it", async () => {
  server.answers["POST /api/outbox"] = [locked, [201, { id: "sent" }]];
  server.answers[UNLOCK] = [opened];

  const res = await fetchWithAccess("/api/outbox", { method: "POST", body: "the text" });

  assert.deepEqual(await res.json(), { id: "sent" });
  assert.deepEqual(server.bodies["POST /api/outbox"], ["the text", "the text"]);
  assert.deepEqual(server.bodies[UNLOCK], ["{}"], "the session goes on, so none is asked for");
});

test("many refused requests share one unlocking", async () => {
  server.answers["GET /api/a"] = [locked, [200, "a"]];
  server.answers["GET /api/b"] = [locked, [200, "b"]];
  server.answers["GET /api/c"] = [locked, [200, "c"]];
  server.answers[UNLOCK] = [opened];

  const all = await Promise.all(["/api/a", "/api/b", "/api/c"].map((url) => fetchWithAccess(url)));

  assert.deepEqual(all.map((res) => res.status), [200, 200, 200]);
  assert.equal(server.count(UNLOCK), 1);
});

test("an ended session is replaced, whatever the request was", async () => {
  server.answers["DELETE /api/x"] = [[403, { detail: "device_required" }], [200, {}]];
  server.answers[UNLOCK] = [opened];

  assert.equal((await fetchWithAccess("/api/x", { method: "DELETE" })).status, 200);
  assert.deepEqual(server.bodies[UNLOCK], ['{"session":true}']);
});

test("no answer, a starting server or a proxy's own 403 never ends this browser's way in", async () => {
  let isShutOut = false;
  const stop = onShutOut(() => { isShutOut = true; });
  server.answers["GET /api/a"] = [locked, [200, "a"]];
  server.answers[UNLOCK] = [
    [503, { detail: "unreachable" }], [502, "bad gateway", "text/html"], [403, "forbidden", "text/html"], opened,
  ];

  assert.equal((await fetchWithAccess("/api/a")).status, 200);
  assert.equal(isShutOut, false);
  stop();
});

test("a refused way in is told, and the request gets its refusal back", async () => {
  let isShutOut = false;
  const stop = onShutOut(() => { isShutOut = true; });
  server.answers["GET /api/a"] = [locked];
  server.answers[UNLOCK] = [[403, { detail: "refused" }]];

  assert.equal((await fetchWithAccess("/api/a")).status, 423);
  assert.equal(isShutOut, true);
  stop();
});

test("a cookie that opens only somebody else who shares the browser lets nobody in", async () => {
  let isShutOut = false;
  const stop = onShutOut(() => { isShutOut = true; });
  server.answers["GET /api/a"] = [[403, { detail: "device_required" }]];
  server.answers[UNLOCK] = [[200, { unlocked: ["somebody-else"], sessions: [] }]];

  assert.equal((await fetchWithAccess("/api/a")).status, 403);
  assert.equal(isShutOut, true);
  stop();
});

test("the application's other refusals pass through untouched", async () => {
  server.answers["GET /api/a"] = [[403, { detail: "not yours" }]];
  server.answers["GET /api/b"] = [[423, { detail: "folder is locked by a sync" }]];

  assert.equal((await fetchWithAccess("/api/a")).status, 403);
  assert.equal((await fetchWithAccess("/api/b")).status, 423);
  assert.equal(server.count(UNLOCK), 0);
});

test("a request that is given up on while the server is locked is not sent later", async () => {
  server.answers["POST /api/archive"] = [locked, [200, {}]];
  let answer!: (value: Response) => void;
  const slow = new Promise<Response>((resolve) => { answer = resolve; });
  mock.method(globalThis, "fetch", (url: string, init?: RequestInit) =>
    url === "/api/unlock" ? slow : server.fetch(url, init));
  const given = new AbortController();

  const sent = fetchWithAccess("/api/archive", { method: "POST", signal: given.signal });
  given.abort(new DOMException("too long", "TimeoutError"));
  await assert.rejects(sent, { name: "TimeoutError" });
  answer(new Response(JSON.stringify({ unlocked: [ME] })));
  await slow;

  assert.equal(server.count("POST /api/archive"), 1);
});

test("a page that comes back into view unlocks a server that waits, and says how it stands", async () => {
  const open = { user_id: ME, person: "set_up", locked: false, wanted: false, device: { opener_id: "d" } };
  server.answers[STATE] = [[200, { ...open, locked: true, wanted: true, device: null, locked_since: null }], [200, { ...open, locked: true }], [200, open]];
  server.answers[UNLOCK] = [opened];

  assert.equal((await lookAfterAccess())?.locked, false);
  assert.equal(server.count(UNLOCK), 1);
});

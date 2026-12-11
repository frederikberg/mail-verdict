import { test } from "node:test";
import assert from "node:assert/strict";

import { anchoredScrollTop, isAtEnd, isOwnWrite, nextFollowing, pickAnchor } from "./scroll.ts";

const at = (scrollTop: number) => ({ scrollTop, clientHeight: 500, scrollHeight: 2000 });

test("a short flick up stops following, and only the very end starts it again", () => {
  let following = true;
  following = nextFollowing(following, at(1480), true); // 20 px up
  assert.equal(following, false);
  following = nextFollowing(following, at(1495), true); // close, but not the end
  assert.equal(following, false);
  following = nextFollowing(following, at(1500), true);
  assert.equal(following, true);
});

test("a position the app wrote never changes the latch", () => {
  assert.equal(nextFollowing(false, at(1500), false), false);
  assert.equal(nextFollowing(true, at(200), false), true);
  assert.equal(isOwnWrite(1500, 1500.4), true);
  assert.equal(isOwnWrite(1500, 1480), false);
  assert.equal(isOwnWrite(null, 1500), false);
});

test("the anchor is the first row still visible at the top, and goes back to the same place", () => {
  const rows = [
    { id: "a", top: 0, height: 300 },
    { id: "b", top: 300, height: 400 },
    { id: "c", top: 700, height: 100 },
  ];
  const anchor = pickAnchor(rows, 450);
  assert.deepEqual(anchor, { id: "b", offset: -150 });
  // 900 px of older items loaded above: b moved to 1200.
  assert.equal(anchoredScrollTop(anchor!, 1200), 1350);
  // A fractional layout position is written as a whole pixel.
  assert.equal(anchoredScrollTop({ id: "b", offset: -150.4 }, 1200.2), 1351);
});

test("the end allows for sub-pixel rounding", () => {
  assert.equal(isAtEnd({ scrollTop: 1498.5, clientHeight: 500, scrollHeight: 2000 }), true);
  assert.equal(isAtEnd({ scrollTop: 1490, clientHeight: 500, scrollHeight: 2000 }), false);
});

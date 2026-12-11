/**
 * The transcript's scroll position, owned by one writer. Browser scroll
 * anchoring is switched off on the container (Safari has none, and it
 * stops itself whenever rows are positioned or resized), and every height
 * change is corrected here instead:
 *
 * - While following, the view stays at the end as text streams in, cards
 *   grow and the composer changes height.
 * - Otherwise the row at the top of the viewport stays exactly where it
 *   was, whatever changes above or below it -- an older page loading, a
 *   card above being answered and folding, an activity line unfolding.
 *
 * Following is the latch in lib/assistant/scroll.ts: only the person's
 * own scrolling, back to the very end, turns it on again.
 */

import { useCallback, useEffect, useRef, useState } from "react";

import {
  anchoredScrollTop,
  isAtEnd,
  isOwnWrite,
  nextFollowing,
  pickAnchor,
  wantsOlder,
  type Anchor,
  type RowBox,
} from "@/lib/assistant/scroll";

/** Quiet time after the last input or scroll event at which a gesture
 * counts as over. */
const SETTLE_MS = 200;

export function useTranscriptScroll(onNearTop: () => void) {
  const [scroller, setScroller] = useState<HTMLDivElement | null>(null);
  const [content, setContent] = useState<HTMLDivElement | null>(null);
  const [atEnd, setAtEnd] = useState(true);
  const followingRef = useRef(true);
  const anchorRef = useRef<Anchor | null>(null);
  const writtenRef = useRef<number | null>(null);
  const gestureRef = useRef(false);
  const settleRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const nearTopRef = useRef(onNearTop);
  nearTopRef.current = onNearTop;

  const rows = useCallback((): RowBox[] => {
    if (!content) return [];
    const base = content.offsetTop;
    const out: RowBox[] = [];
    for (const el of content.querySelectorAll<HTMLElement>(":scope > [data-item-id]")) {
      out.push({ id: el.dataset.itemId!, top: base + el.offsetTop, height: el.offsetHeight });
    }
    return out;
  }, [content]);

  const write = useCallback(
    (top: number) => {
      if (!scroller) return;
      const target = Math.max(0, Math.min(Math.round(top), scroller.scrollHeight - scroller.clientHeight));
      if (Math.abs(scroller.scrollTop - target) < 1) return;
      writtenRef.current = target;
      scroller.scrollTop = target;
    },
    [scroller],
  );

  const toEnd = useCallback(() => {
    if (scroller) write(scroller.scrollHeight - scroller.clientHeight);
  }, [scroller, write]);

  // Heights changed: follow the end, or hold the anchor row still.
  useEffect(() => {
    if (!scroller || !content) return;
    const correct = () => {
      if (followingRef.current) {
        toEnd();
        return;
      }
      const anchor = anchorRef.current;
      if (!anchor) return;
      const el = content.querySelector<HTMLElement>(`:scope > [data-item-id="${CSS.escape(anchor.id)}"]`);
      if (el) write(anchoredScrollTop(anchor, content.offsetTop + el.offsetTop));
    };
    const observer = new ResizeObserver(correct);
    observer.observe(content);
    observer.observe(scroller);
    correct();
    return () => observer.disconnect();
  }, [scroller, content, toEnd, write]);

  // Scroll events: the latch, the anchor, the edge, and paging back.
  useEffect(() => {
    if (!scroller) return;
    const settle = () => {
      if (settleRef.current) clearTimeout(settleRef.current);
      settleRef.current = setTimeout(() => {
        gestureRef.current = false;
      }, SETTLE_MS);
    };
    const onGesture = () => {
      gestureRef.current = true;
      settle();
    };
    const onScroll = () => {
      const g = { scrollTop: scroller.scrollTop, clientHeight: scroller.clientHeight, scrollHeight: scroller.scrollHeight };
      const own = isOwnWrite(writtenRef.current, g.scrollTop);
      if (own) writtenRef.current = null;
      followingRef.current = nextFollowing(followingRef.current, g, gestureRef.current && !own);
      anchorRef.current = pickAnchor(rows(), g.scrollTop);
      setAtEnd(isAtEnd(g));
      if (gestureRef.current) settle();
      if (wantsOlder(g)) nearTopRef.current();
    };
    const options = { passive: true } as const;
    scroller.addEventListener("scroll", onScroll, options);
    scroller.addEventListener("wheel", onGesture, options);
    scroller.addEventListener("touchstart", onGesture, options);
    scroller.addEventListener("touchmove", onGesture, options);
    scroller.addEventListener("pointerdown", onGesture, options);
    scroller.addEventListener("keydown", onGesture);
    return () => {
      scroller.removeEventListener("scroll", onScroll);
      scroller.removeEventListener("wheel", onGesture);
      scroller.removeEventListener("touchstart", onGesture);
      scroller.removeEventListener("touchmove", onGesture);
      scroller.removeEventListener("pointerdown", onGesture);
      scroller.removeEventListener("keydown", onGesture);
      if (settleRef.current) clearTimeout(settleRef.current);
    };
  }, [scroller, rows]);

  /** Back to the newest item, following again. */
  const jumpToEnd = useCallback(() => {
    followingRef.current = true;
    setAtEnd(true);
    toEnd();
  }, [toEnd]);

  return { setScroller, setContent, atEnd, jumpToEnd };
}

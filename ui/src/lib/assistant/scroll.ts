/**
 * The decisions behind the transcript's scrolling, free of the DOM so they
 * can be tested: when the view follows new output at the bottom, which row
 * it holds still while rows above it change height, and where that row has
 * to be put back.
 *
 * Following is a latch, not a distance: a deliberate move away from the end
 * stops it, and only coming back to the very end -- by the person's own
 * scrolling -- starts it again. A position the app wrote itself never
 * re-arms it, and a short flick up never snaps back down.
 */

/** How close to the end still counts as at the end, in pixels. */
export const END_TOLERANCE_PX = 2;

export interface ScrollGeometry {
  scrollTop: number;
  clientHeight: number;
  scrollHeight: number;
}

export function isAtEnd(g: ScrollGeometry): boolean {
  return g.scrollHeight - g.clientHeight - g.scrollTop <= END_TOLERANCE_PX;
}

/** The latch after a scroll event. `byPerson` is false for a position the
 * app itself wrote, which leaves the latch as it was. */
export function nextFollowing(following: boolean, g: ScrollGeometry, byPerson: boolean): boolean {
  if (!byPerson) return following;
  return isAtEnd(g);
}

export interface RowBox {
  id: string;
  /** Offset of the row's top inside the scrolled content. */
  top: number;
  height: number;
}

export interface Anchor {
  id: string;
  /** How far the row's top sat below the viewport's top edge (negative:
   * above it, the row cut off). */
  offset: number;
}

/** The row at the top of the viewport: the first one whose bottom is below
 * the viewport's top edge. Rows are in content order. */
export function pickAnchor(rows: readonly RowBox[], scrollTop: number): Anchor | null {
  for (const row of rows) {
    if (row.top + row.height > scrollTop) return { id: row.id, offset: row.top - scrollTop };
  }
  return null;
}

/** The scroll position that puts the anchor row back where it was, as a
 * whole pixel (the browser stores whole pixels; a fraction written and
 * read back lands a pixel off). */
export function anchoredScrollTop(anchor: Anchor, rowTopNow: number): number {
  return Math.max(0, Math.round(rowTopNow - anchor.offset));
}

/** Whether a scroll event is the echo of the app's own write. */
export function isOwnWrite(written: number | null, scrollTop: number): boolean {
  return written !== null && Math.abs(written - scrollTop) <= 1;
}

/** Whether the reader is close enough to the top that older items should
 * be loaded now, a screen or two before they would be seen. */
export function wantsOlder(g: ScrollGeometry): boolean {
  return g.scrollTop < g.clientHeight * 1.5;
}

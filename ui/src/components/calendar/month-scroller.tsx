"use client";

/**
 * The continuous month view: a finite, huge, index-addressable list of
 * uniform-height week rows, absolutely positioned over one spacer. See the
 * design notes in the branch's commit history for why every row has the
 * same height and why this is hand-rolled rather than a virtualization
 * library -- in short, a whole-list resize needs a compensation this
 * component alone controls, and `scrollTop` needs exactly one writer.
 *
 * Position is identity, never pixels: `calendarDateAtom` holds the anchor
 * date -- the week whose row currently spans the anchor line, a fixed
 * fraction of the viewport down from the top rather than the top row
 * itself, so the weeks on both sides stay in view (see month-window.ts's
 * `computeAnchorWeek`). `scrollToWeek` writes `scrollTop` for external
 * navigation (Today, the mini-month, the toolbar arrows), placing the
 * target week's row on that same line; `applyMeasurement` writes it for a
 * mount or a resize, correcting for whatever rowHeight just became. The
 * scroll listener writes the week at the anchor back into the atom, and
 * remembers the Date objects it wrote so the navigation effect can tell
 * them from an external write when they come back around a render later.
 *
 * Two more things are deliberately NOT driven by the raw scroll position:
 *
 * - React state changes only when the rendered week RANGE actually moves,
 *   never per pixel -- `renderRange` is re-derived on every scroll event,
 *   holds while enough mounted rows are left beyond the view on both sides
 *   (so nudging a week or two mounts nothing), and is only committed via
 *   `setState` when it differs from
 *   what's already rendered (a functional update returning the previous
 *   object when nothing changed, so React bails out with no re-render at
 *   all). `MonthWeekRow` is memoized on top of that, so even the rare
 *   range-changing commit only re-renders the rows that actually entered
 *   or left, never the whole grid.
 * - The URL only catches up once scrolling **settles** -- a fixed quiet period with
 *   no scroll event, reset on every one. This is deliberately NOT the
 *   native `scrollend` event: it fires after every discrete wheel tick,
 *   not only when scrolling truly stops (measured -- a rapid series of
 *   plain wheel ticks each got their own `scrollend`, which turned every
 *   tick into a full URL write and cascaded into an app-wide re-render,
 *   far worse than the per-pixel state churn this file exists to avoid).
 *   The *fetch* window (which months are actually requested) commits at
 *   settle too, and additionally whenever the render range moves while
 *   scrolling slower than a fling -- so reading at a steady pace, which
 *   never pauses long enough to settle, finds each month already loaded
 *   by the time its rows scroll into view.
 *   The same timer also fixes the unrelated Safari bug the settle
 *   mechanism used to have: `programmaticScrollRef` was previously cleared
 *   only by `onScrollEnd`, which Safari never fires at all, so it stayed
 *   stuck true forever after any Today/mini-month jump there. A fast flick
 *   over years of months already answers instantly from cache and must
 *   not fire a request per row passed; the jotai atom, by contrast, is
 *   written on every row crossed, cheaply, so the toolbar and mini-month
 *   track the scroll live.
 */

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useAtomValue, useSetAtom } from "jotai";
import { useCalendarUrlWriter } from "@/hooks/use-calendar-navigate";
import { useCalendars } from "@/hooks/use-calendars";
import { AlertTriangle, Loader2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { hiddenCalendarIds, useKeepEventChunksWarm, useRetryEventChunks } from "@/hooks/use-events";
import { calendarDateAtom } from "@/lib/atoms";
import {
  WEEK_INDEX_MAX,
  WEEK_INDEX_MIN,
  dateToWeekIndex,
  format,
  weekIndexToDate,
} from "@/lib/dates";
import { MonthWeekRow } from "@/components/calendar/month-week-row";
import {
  type RenderRange,
  type ScrollPosition,
  anchorOffset,
  computeAnchorWeek,
  computeFetchWindow,
  computeRenderRange,
  failedMonthsNotice,
  nextRenderRange,
  positionAt,
  restorePosition,
  sameMonthSet,
  sameRange,
  scrollTopForAnchorWeek,
} from "@/components/calendar/month-window";
import { WEEK_NUMBER_GUTTER_WIDTH, type SelectEventHandler } from "@/components/calendar/layout";

const ROWS_PER_SCREEN_DESKTOP = 6;
const ROWS_PER_SCREEN_COMPACT = 8;
const MIN_ROW_HEIGHT = 72;
const MAX_ROW_HEIGHT = 180;
/** ~1.5 screens of margin each side of the visible range. */
const RENDER_MARGIN_ROWS = 8;
/** Rows the mounted range keeps beyond the visible ones before scrolling
 * re-centres it (see month-window.ts's `nextRenderRange`). */
const RENDER_KEEP_ROWS = 2;
/** How long scrolling has to be quiet before it's "settled": the URL and
 * the fetch window both catch up at this point, not on every scroll
 * event. Short enough that a genuine pause feels immediate, long enough
 * that a fast flick's intermediate rows never register as a pause. */
const SCROLL_SETTLE_MS = 200;
/** Scroll speed, in px per ms, above which the view counts as flinging:
 * rows mounting while it is fling-mount light (dates only, no chips) and
 * fill in once scrolling settles. A single wheel tick animates at roughly
 * 1 px/ms, a deliberate fast flick at 10 px/ms and more, so this separates
 * the two with room on both sides. Rows already showing their events
 * never downgrade -- see MonthWeekRow's `light`. */
const FLING_PX_PER_MS = 3;

const WEEKDAY_LABELS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

/** Where each shape of the scroller last was, kept across unmounts: opening
 * a day or week replaces this view, and coming back has to land exactly
 * where the reader left it, not on the anchor week's row top. Module scope
 * because nothing else outlives the unmount; keyed by shape since the two
 * lay out different numbers of rows. */
const lastPosition: Record<"desktop" | "compact", ScrollPosition | null> = {
  desktop: null,
  compact: null,
};

const INITIAL_RENDER_RANGE = computeRenderRange(
  0, 0, MIN_ROW_HEIGHT, RENDER_MARGIN_ROWS, WEEK_INDEX_MIN, WEEK_INDEX_MAX,
);

interface MonthScrollerProps {
  /** Phone shape: smaller rows, dots instead of chips, no spanning bars. */
  compact?: boolean;
  onSelectEvent: SelectEventHandler;
  onSelectDay: (date: Date) => void;
  /** A week number was clicked -- opens the week view on that week. */
  onSelectWeek: (date: Date) => void;
}

export function MonthScroller({ compact = false, onSelectEvent, onSelectDay, onSelectWeek }: MonthScrollerProps) {
  const calendarDate = useAtomValue(calendarDateAtom);
  const setCalendarDate = useSetAtom(calendarDateAtom);
  const writeUrl = useCalendarUrlWriter();
  const containerRef = useRef<HTMLDivElement>(null);

  const [rowHeight, setRowHeight] = useState(MIN_ROW_HEIGHT);
  const [monthLabel, setMonthLabel] = useState("");
  const [renderRange, setRenderRange] = useState<RenderRange>(INITIAL_RENDER_RANGE);
  /** True while the reader is flinging (see FLING_PX_PER_MS); cleared when
   * scrolling settles. Rows mounting meanwhile render light. */
  const [flinging, setFlinging] = useState(false);
  const lastScrollSampleRef = useRef<{ top: number; at: number } | null>(null);
  /** The months actually requested from the server -- see the file header
   * for why this lags `renderRange` until scrolling settles. */
  const [committedMonths, setCommittedMonths] = useState<ReadonlySet<string>>(() => new Set());
  const committedMonthsList = useMemo(() => Array.from(committedMonths), [committedMonths]);
  const failedMonths = useKeepEventChunksWarm(committedMonthsList);
  const retryChunks = useRetryEventChunks();
  const [retrying, setRetrying] = useState(false);

  // One calendars subscription for the whole grid, handed to every row as
  // two memoized props -- see MonthWeekRowProps for why the rows must not
  // subscribe themselves.
  const { data: calendars } = useCalendars();
  const calendarById = useMemo(
    () => new Map((calendars ?? []).map((c) => [c.id, c])), [calendars],
  );
  const hidden = useMemo(() => hiddenCalendarIds(calendars), [calendars]);

  const rowHeightRef = useRef(rowHeight);
  rowHeightRef.current = rowHeight;
  const viewportHeightRef = useRef(0);
  const scrollTopRef = useRef(0);
  const renderRangeRef = useRef(renderRange);
  renderRangeRef.current = renderRange;

  const shape = compact ? "compact" : "desktop";
  /** Where this mount starts: the saved position when the week being
   * opened was on screen when the reader left, else that week's row top. */
  const [initial] = useState(() => restorePosition(lastPosition[shape], dateToWeekIndex(calendarDate)));
  const currentWeekRef = useRef<number>(initial.week);
  /** The Date objects `handleScroll` itself wrote into calendarDateAtom.
   * A render carrying one of them can commit after the scroll has already
   * moved `currentWeekRef` a row further on, so comparing week numbers
   * alone reads that stale render as a navigation and scrolls back a row.
   * Identity is exact: every external write is a Date this component never
   * saw. */
  const selfWrittenDatesRef = useRef<WeakSet<Date>>(null!);
  if (selfWrittenDatesRef.current === null) {
    // A restored position's anchor week can differ from calendarDate's own
    // (a day opened from the top row, then Back): that date is already
    // satisfied by the restore and must not read as a navigation.
    selfWrittenDatesRef.current = new WeakSet([calendarDate]);
  }
  const mountedRef = useRef(false);
  /** True from the moment `scrollToWeek` issues a programmatic scroll until
   * it settles. While true, `handleScroll` still tracks the viewport for
   * rendering (the header label, which rows to render) but does not write
   * `calendarDateAtom` back -- the anchor `scrollToWeek` is animating
   * towards (e.g. today's own weekday) is already correct, and the scroll
   * events fired mid-animation only ever see whatever row is passing under
   * the anchor line, which is not the same date. */
  const programmaticScrollRef = useRef(false);
  /** Set before a rowHeight change lands (initial mount, or a resize), so
   * the effect that applies it knows which week to restore and how far
   * through that row the reader was -- an absolute value computed from a
   * pre-mutation snapshot, never an increment. */
  const pendingScrollRef = useRef<{ week: number; fraction: number } | null>(initial);

  const totalHeight = (WEEK_INDEX_MAX - WEEK_INDEX_MIN + 1) * rowHeight;

  // Same computation as the week written into calendarDateAtom below, so the
  // header and the top-left date can never disagree about which week is
  // current -- both read off computeAnchorWeek with the same inputs, and
  // both name the month from the week's Monday (weekIndexToDate's own
  // day), the same day calendarDateAtom itself holds while scrolling
  // (see handleScroll below) and the toolbar (calendar-toolbar.tsx)
  // formats directly. A week spanning a month boundary needs one
  // consistent answer for "which month is this", and Monday is the day
  // every other consumer of the anchor already agrees on.
  const updateMonthLabel = useCallback((top: number, viewportHeight: number, height: number) => {
    if (height <= 0) return;
    const anchorWeek = computeAnchorWeek(top, viewportHeight, height, WEEK_INDEX_MIN);
    const clamped = Math.min(WEEK_INDEX_MAX, Math.max(WEEK_INDEX_MIN, anchorWeek));
    setMonthLabel(format(weekIndexToDate(clamped), "MMMM yyyy"));
  }, []);

  /** Commits a new fetch window, but only replaces `committedMonths` when
   * its content actually differs -- so a settle that lands back where an
   * earlier one already committed bails out like any other unchanged
   * state, rather than forcing every warmed query to re-diff. */
  const commitFetchWindow = useCallback((range: RenderRange) => {
    const months = computeFetchWindow(range);
    setCommittedMonths((prev) => (sameMonthSet(months, prev) ? prev : new Set(months)));
  }, []);

  // `settle` (below) needs the latest writeUrl/commitFetchWindow without
  // being recreated itself -- it's scheduled fresh via setTimeout on every
  // scroll event, and a stable identity means resetSettleTimer doesn't
  // have to change either (writeUrl's own identity changes whenever
  // calendarDateAtom does, which is exactly every row crossed).
  const writeUrlRef = useRef(writeUrl);
  writeUrlRef.current = writeUrl;
  const commitFetchWindowRef = useRef(commitFetchWindow);
  commitFetchWindowRef.current = commitFetchWindow;

  const settleTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const settle = useCallback(() => {
    if (settleTimerRef.current) {
      clearTimeout(settleTimerRef.current);
      settleTimerRef.current = null;
    }
    // Fixes the Safari bug the file header describes: nothing here depends
    // on `scrollend`, so this flag is cleared uniformly on every browser
    // rather than staying stuck true forever after a programmatic jump.
    programmaticScrollRef.current = false;
    lastScrollSampleRef.current = null;
    setFlinging(false);
    writeUrlRef.current();
    commitFetchWindowRef.current(renderRangeRef.current);
  }, []);

  const resetSettleTimer = useCallback(() => {
    if (settleTimerRef.current) clearTimeout(settleTimerRef.current);
    settleTimerRef.current = setTimeout(settle, SCROLL_SETTLE_MS);
  }, [settle]);

  useEffect(() => () => {
    if (settleTimerRef.current) clearTimeout(settleTimerRef.current);
  }, []);

  // Measure the viewport and derive rowHeight from it -- never estimated,
  // always computed, so every row is exactly the height the viewport
  // implies. A ResizeObserver (not just `window.resize`) so a sidebar
  // toggle or panel resize is caught too.
  //
  // Measuring and correcting scrollTop happen in the same synchronous call,
  // both against the value `applyMeasurement` just computed -- never against
  // the `rowHeight` state, which cannot reflect it until a later render.
  // React runs every layout effect for a commit against that commit's own
  // state, so a `setRowHeight` queued by the *first* layout effect is not
  // yet visible to a *second* one in the same commit; a scroll correction
  // that read `rowHeight` from its own effect's dependency landed one
  // render too early, against the old scale, and by the time the corrected
  // rowHeight actually rendered there was nothing left in pendingScrollRef
  // to correct it with -- the exact mismatch this component exists to
  // prevent, silently reintroduced by routing the correction through state.
  //
  // A mount or resize commits the fetch window immediately, unlike organic
  // scrolling -- it's a single discrete jump, not a stream of events that
  // needs settling, and the initial paint should already have real data
  // warm rather than waiting out SCROLL_SETTLE_MS for no reason.
  useLayoutEffect(() => {
    const container = containerRef.current;
    if (!container) return;
    const rowsPerScreen = compact ? ROWS_PER_SCREEN_COMPACT : ROWS_PER_SCREEN_DESKTOP;

    // Snapshot which week is at the anchor and how far through it the
    // anchor line falls, before rowHeight (or the viewport height, which
    // the anchor line's own offset scales with) changes under them -- an
    // absolute value computed from a pre-mutation snapshot. Skipped on the
    // true first mount only: pendingScrollRef's own useRef initializer
    // already holds the right target then, and the container has not been
    // positioned yet to snapshot from.
    function snapshotPending() {
      const prevRowHeight = rowHeightRef.current;
      const week = currentWeekRef.current;
      const anchorPoint = container!.scrollTop + anchorOffset(viewportHeightRef.current);
      const weekTop = (week - WEEK_INDEX_MIN) * prevRowHeight;
      const fraction = prevRowHeight > 0 ? (anchorPoint - weekTop) / prevRowHeight : 0;
      pendingScrollRef.current = { week, fraction };
    }

    function applyMeasurement() {
      const h = container!.clientHeight;
      viewportHeightRef.current = h;
      const next = Math.min(MAX_ROW_HEIGHT, Math.max(MIN_ROW_HEIGHT, Math.floor(h / rowsPerScreen) || MIN_ROW_HEIGHT));
      rowHeightRef.current = next;
      setRowHeight(next);

      const pending = pendingScrollRef.current;
      if (!pending) return;
      const weekTop = (pending.week - WEEK_INDEX_MIN) * next;
      const anchorPoint = weekTop + pending.fraction * next;
      // Whole pixels, as the browser stores scrollTop: a restored fraction
      // carries float error, and the browser truncating 4211.9999 to 4211
      // is a pixel lost per round trip.
      const top = Math.round(anchorPoint - anchorOffset(h));
      // Same reasoning as scrollToWeek's own write below: this is our own
      // repositioning, not a reader scroll, and the target week is already
      // known -- currentWeekRef.current, untouched. Guarding it the same
      // way means the scroll event this write fires can never recompute a
      // week and overwrite the atom, whatever rounding the browser applies
      // to a fractional scrollTop.
      programmaticScrollRef.current = true;
      container!.scrollTop = top;
      pendingScrollRef.current = null;
      scrollTopRef.current = top;
      lastPosition[shape] = positionAt(top, h, next, WEEK_INDEX_MIN);
      updateMonthLabel(top, h, next);
      const range = computeRenderRange(top, h, next, RENDER_MARGIN_ROWS, WEEK_INDEX_MIN, WEEK_INDEX_MAX);
      setRenderRange((prev) => (sameRange(prev, range) ? prev : range));
      commitFetchWindow(range);
      mountedRef.current = true;
    }

    if (mountedRef.current) snapshotPending();
    applyMeasurement();

    const observer = new ResizeObserver(() => {
      const el = containerRef.current;
      if (!el) return;
      snapshotPending();
      applyMeasurement();
    });
    observer.observe(container);
    return () => observer.disconnect();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [compact, shape, updateMonthLabel, commitFetchWindow]);

  const scrollToWeek = useCallback(
    (week: number, behavior: ScrollBehavior) => {
      currentWeekRef.current = week;
      const container = containerRef.current;
      if (!container) return;
      programmaticScrollRef.current = true;
      const top = scrollTopForAnchorWeek(
        week, viewportHeightRef.current, rowHeightRef.current, WEEK_INDEX_MIN,
      );
      container.scrollTo({ top, behavior });
    },
    [],
  );

  // External navigation (Today, the mini-month, the toolbar arrows) writes
  // calendarDateAtom; this is the one place that turns that into a scroll.
  useEffect(() => {
    if (selfWrittenDatesRef.current.has(calendarDate)) return;
    const week = dateToWeekIndex(calendarDate);
    if (week === currentWeekRef.current) return;
    // The header must not wait for the scroll it is about to trigger:
    // updateMonthLabel otherwise only runs from the scroll events a
    // smooth-scroll animation happens to fire, and the toolbar (which
    // reads calendarDateAtom directly) has already moved on by then --
    // exactly the gap that let the two disagree about the current month
    // after a jump this component itself has not finished animating.
    // Named the same way updateMonthLabel itself does (the week's Monday),
    // so the eventual settle from the scroll this triggers agrees with
    // this immediate value rather than overwriting it with a different
    // day's month once the animation lands.
    const clamped = Math.min(WEEK_INDEX_MAX, Math.max(WEEK_INDEX_MIN, week));
    setMonthLabel(format(weekIndexToDate(clamped), "MMMM yyyy"));
    scrollToWeek(week, mountedRef.current ? "smooth" : "instant");
  }, [calendarDate, scrollToWeek]);

  // A restored anchor week can differ from calendarDate's own week; move the
  // atom onto it once, as the scroll listener would have, so the toolbar and
  // the header name the same month.
  useEffect(() => {
    if (initial.week === dateToWeekIndex(calendarDate)) return;
    const date = weekIndexToDate(initial.week);
    selfWrittenDatesRef.current.add(date);
    setCalendarDate(date);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const handleScroll = useCallback(() => {
    const container = containerRef.current;
    if (!container) return;
    const top = container.scrollTop;
    scrollTopRef.current = top;
    lastPosition[shape] = positionAt(top, viewportHeightRef.current, rowHeightRef.current, WEEK_INDEX_MIN);
    updateMonthLabel(top, viewportHeightRef.current, rowHeightRef.current);

    const range = nextRenderRange(
      renderRangeRef.current, top, viewportHeightRef.current, rowHeightRef.current,
      RENDER_MARGIN_ROWS, RENDER_KEEP_ROWS, WEEK_INDEX_MIN, WEEK_INDEX_MAX,
    );
    // The functional-update form is what makes this a no-op commit when
    // the range hasn't moved: returning the same object React already
    // holds is an Object.is match, so it bails out before re-rendering
    // anything -- the mechanism behind "zero commits for a wheel movement
    // that stays inside the mounted margin".
    const rangeMoved = !sameRange(renderRangeRef.current, range);
    renderRangeRef.current = range;
    setRenderRange((prev) => (sameRange(prev, range) ? prev : range));

    // Velocity from the last two scroll events -- a fling mounts rows light
    // (see FLING_PX_PER_MS); `settle` is what turns it back off, so a fling
    // that slows down still fills in only once it has actually stopped.
    const now = performance.now();
    const sample = lastScrollSampleRef.current;
    if (sample && now > sample.at) {
      const velocity = Math.abs(top - sample.top) / (now - sample.at);
      if (velocity > FLING_PX_PER_MS) setFlinging(true);
      // Reading pace: fetch the months the new rows need now, not at the
      // settle a steady scroll never reaches. commitFetchWindow bails out
      // unless a month actually entered, so this is a request per month.
      else if (rangeMoved) commitFetchWindowRef.current(range);
    }
    lastScrollSampleRef.current = { top, at: now };

    resetSettleTimer();

    if (programmaticScrollRef.current) return;

    const week = computeAnchorWeek(top, viewportHeightRef.current, rowHeightRef.current, WEEK_INDEX_MIN);
    if (week !== currentWeekRef.current) {
      currentWeekRef.current = week;
      // Cheap: writes only the jotai atom, so the toolbar and mini-month
      // follow scroll without paying for a Next.js navigation on every row
      // crossed. The URL itself catches up once, in `settle`.
      const date = weekIndexToDate(week);
      selfWrittenDatesRef.current.add(date);
      setCalendarDate(date);
    }
  }, [shape, updateMonthLabel, resetSettleTimer, setCalendarDate]);

  // Read against the mounted rows rather than the fetch window, so the
  // notice names only months whose rows the reader can reach.
  const failedNotice = failedMonthsNotice(failedMonths, renderRange);
  const retryFailed = useCallback(async () => {
    setRetrying(true);
    try {
      await retryChunks(failedMonths);
    } finally {
      setRetrying(false);
    }
  }, [retryChunks, failedMonths]);

  const renderedWeeks: number[] = [];
  for (let w = renderRange.start; w <= renderRange.end; w++) renderedWeeks.push(w);

  return (
    <div className="flex h-full min-h-0 flex-col">
      {!compact && (
        <div className="flex items-center justify-between border-b px-3 py-1.5">
          <span className="text-sm font-medium" data-testid="month-grid-title">
            {monthLabel}
          </span>
        </div>
      )}
      <div className="flex border-b bg-muted/20 text-xs text-muted-foreground">
        {!compact && <div style={{ width: WEEK_NUMBER_GUTTER_WIDTH }} className="shrink-0" />}
        {WEEKDAY_LABELS.map((label) => (
          <div key={label} className="flex-1 px-1 py-1 text-center">
            {label}
          </div>
        ))}
      </div>
      {/* The notice floats over the grid rather than taking a row of its
          own: a change of the scroller's height re-derives every row's. */}
      <div className="relative min-h-0 flex-1">
        {failedNotice && (
          <div
            role="alert"
            className="absolute inset-x-0 bottom-3 z-10 mx-auto flex w-fit max-w-[calc(100%-1.5rem)] flex-wrap items-center gap-x-3 gap-y-1 rounded-md border bg-background px-3 py-2 text-sm shadow-md"
          >
            <span className="flex items-center gap-1.5">
              <AlertTriangle className="h-4 w-4 shrink-0 text-destructive" />
              {failedNotice}
            </span>
            <Button variant="outline" size="sm" onClick={retryFailed} disabled={retrying}>
              {retrying && <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" />}
              Retry
            </Button>
          </div>
        )}
        <div
          ref={containerRef}
          onScroll={handleScroll}
          className="no-scrollbar h-full overflow-y-auto"
          style={{ overflowAnchor: "none" }}
        >
          <div className="relative" style={{ height: totalHeight }}>
            {renderedWeeks.map((w) => (
              <div
                key={w}
                className="absolute inset-x-0"
                style={{ top: (w - WEEK_INDEX_MIN) * rowHeight, height: rowHeight }}
              >
                <MonthWeekRow
                  weekIndex={w}
                  rowHeight={rowHeight}
                  compact={compact}
                  light={flinging}
                  calendarById={calendarById}
                  hiddenCalendarIds={hidden}
                  onSelectEvent={onSelectEvent}
                  onSelectDay={onSelectDay}
                  onSelectWeek={onSelectWeek}
                />
              </div>
            ))}
          </div>
        </div>
      </div>
    </div>
  );
}

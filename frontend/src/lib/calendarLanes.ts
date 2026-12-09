/**
 * Reservation calendar geometry (issue #1903): where a reservation block is
 * drawn in its device row, and which sub-lane it takes so that no block covers
 * another.
 *
 * A block is drawn from `left` to `left + width`, both in percent of the row's
 * time track. `left` is the block's start, clamped to the range; `width` is its
 * clamped duration, but never less than `MIN_BLOCK_WIDTH_PCT`, so a very short
 * reservation still draws a sliver. A block that the minimum width would
 * carry past the right edge is moved left to end at it (issue #1919), so every
 * block whose times parse lies inside the track: `left >= 0` and
 * `left + width <= 100`. The page draws the button with exactly that width
 * (it has no padding or border of its own, which would otherwise floor its
 * width at the padding and make it wider on screen than these numbers say).
 */

/** The narrowest a block is drawn, in percent of the row's time track. */
export const MIN_BLOCK_WIDTH_PCT = 0.5;

/**
 * Row geometry. A row with one lane keeps its classic layout: the track has a
 * 40 px minimum height and the block is inset 4 px top and bottom
 * (`top-1 h-[calc(100%-8px)]`); the device label cell (`py-3`, one 20 px line)
 * makes that row 44 px tall, so its block is 36 px. A row with more lanes
 * stacks 36 px blocks 4 px apart, with the same 4 px inset above the first and
 * below the last, so every block on the page is the same height.
 */
export const SINGLE_LANE_MIN_HEIGHT_PX = 40;
export const LANE_INSET_PX = 4;
export const LANE_BLOCK_HEIGHT_PX = 36;
export const LANE_GAP_PX = 4;

/** Where one block is drawn: the page's style numbers and the same extent in ms. */
export interface CalendarBlockExtent {
  /** CSS `left`, percent of the track. */
  leftPct: number;
  /** CSS `width`, percent of the track, at least `MIN_BLOCK_WIDTH_PCT`. */
  widthPct: number;
  /**
   * The drawn left edge as an instant: the start clamped to the range, or the
   * range end less the minimum width's share of the range when that is
   * earlier (a block the minimum width would carry past the range end).
   */
  startMs: number;
  /**
   * The drawn right edge as an instant: the end clamped to the range, or the
   * start plus the minimum width's share of the range when that is later,
   * never past the range end.
   */
  endMs: number;
}

/**
 * The drawn extent of a reservation from `startTime` to `endTime` in the range
 * `[rangeStartMs, rangeEndMs)`. `leftPct` and `widthPct` are what the page puts
 * in the block's style; `startMs` and `endMs` are the same two edges as
 * instants (percent times the range over 100, plus the range start), which
 * `assignLanes` compares, so the packer judges a block by where it is drawn,
 * the move to the right edge included. Comparing instants rather than
 * percents keeps two blocks whose times touch exactly (one ends at the instant
 * the next starts) touching, where a sum of two rounded percents could cross
 * by a rounding error.
 */
export function calendarBlockExtent(
  startTime: string,
  endTime: string,
  rangeStartMs: number,
  rangeEndMs: number,
): CalendarBlockExtent {
  const rangeMs = rangeEndMs - rangeStartMs;
  const clampedStart = Math.max(new Date(startTime).getTime(), rangeStartMs);
  const clampedEnd = Math.min(new Date(endTime).getTime(), rangeEndMs);
  const startPct = ((clampedStart - rangeStartMs) / rangeMs) * 100;
  const widthPct = Math.max(((clampedEnd - clampedStart) / rangeMs) * 100, MIN_BLOCK_WIDTH_PCT);
  const minWidthMs = (rangeMs * MIN_BLOCK_WIDTH_PCT) / 100;
  // A block the minimum width would carry past the end of the range is moved
  // left to end at the track's right edge (issue #1919), here and in the
  // instants below alike. Capping at `100 - widthPct` also makes
  // `leftPct + widthPct <= 100` hold exactly in floating point, not just up to
  // a rounding error. Written as a comparison rather than `Math.min` so a
  // block whose end does not parse (`widthPct` is NaN) keeps its start as its
  // `left`, as it did before.
  const maxLeftPct = 100 - widthPct;
  const leftPct = startPct > maxLeftPct ? maxLeftPct : startPct;
  return {
    leftPct,
    widthPct,
    startMs: Math.min(clampedStart, rangeEndMs - minWidthMs),
    endMs: Math.min(Math.max(clampedEnd, clampedStart + minWidthMs), rangeEndMs),
  };
}

/** One block for `assignLanes`: its drawn extent `[startMs, endMs)` and an id for ties. */
export interface LaneItem {
  id: string;
  startMs: number;
  endMs: number;
}

export interface LaneLayout {
  /** `lanes[i]` is the lane of `items[i]`, 0 at the top. */
  lanes: number[];
  /** How many lanes the row needs: 1 for an empty row or one with no overlap. */
  laneCount: number;
}

/**
 * Lays the blocks of one device row out in sub-lanes.
 *
 * Invariant: no two blocks in one lane intersect, where a block occupies its
 * drawn extent `[startMs, endMs)` (half-open: two blocks that only touch, one
 * ending exactly where the next starts, do not intersect). Since the extent is
 * the drawn one (`calendarBlockExtent`, the minimum width included) and the
 * page's percents are those instants scaled by the range, no two blocks in one
 * lane cover each other on screen, in any view and at any track width.
 *
 * The rule: blocks are taken in order of start, then end, then id, then their
 * position in `items` (so the result does not depend on the input order unless
 * two blocks share all three), and each takes the lowest lane not held by a
 * block it intersects. Taken in start order, a lane is free for a block
 * exactly when the lane's last block ends at or before the block's start, so
 * the lane count equals the most blocks intersecting at one instant, the
 * fewest any layout can use (greedy colouring of an interval graph in start
 * order is optimal).
 *
 * A block whose `startMs` or `endMs` is not finite takes lane 0 and is left
 * out of the rule above: it holds no lane and adds none to the count.
 *
 * Cost: O(n log n) for n blocks: one sort, and each block is pushed to and
 * popped from two binary heaps (lanes in use, by end; free lanes, by index)
 * at most once each.
 */
export function assignLanes(items: readonly LaneItem[]): LaneLayout {
  // A block whose start or end is not a finite instant (a time that does not
  // parse) stays in lane 0 and holds no lane, so it cannot spread its row.
  const order = items
    .map((_, i) => i)
    .filter((i) => Number.isFinite(items[i].startMs) && Number.isFinite(items[i].endMs));
  order.sort((a, b) => {
    const x = items[a];
    const y = items[b];
    if (x.startMs !== y.startMs) return x.startMs - y.startMs;
    if (x.endMs !== y.endMs) return x.endMs - y.endMs;
    if (x.id !== y.id) return x.id < y.id ? -1 : 1;
    return a - b;
  });

  const lanes = new Array<number>(items.length).fill(0);
  // Lanes whose last block may still intersect what comes next, by end then lane.
  const busy = new MinHeap<[number, number]>((p, q) => p[0] - q[0] || p[1] - q[1]);
  // Lanes whose last block ends at or before the current block's start.
  const free = new MinHeap<number>((p, q) => p - q);
  let laneCount = 0;

  for (const i of order) {
    const { startMs, endMs } = items[i];
    while (busy.size > 0 && busy.peek()[0] <= startMs) {
      free.push(busy.pop()[1]);
    }
    const lane = free.size > 0 ? free.pop() : laneCount++;
    lanes[i] = lane;
    busy.push([endMs, lane]);
  }

  return { lanes, laneCount: Math.max(laneCount, 1) };
}

/** The minimum height of a row's time track holding `laneCount` lanes, in px. */
export function laneRowMinHeightPx(laneCount: number): number {
  if (laneCount <= 1) return SINGLE_LANE_MIN_HEIGHT_PX;
  return LANE_INSET_PX * 2 + laneCount * LANE_BLOCK_HEIGHT_PX + (laneCount - 1) * LANE_GAP_PX;
}

/**
 * The vertical position of a block in `lane` of a row with `laneCount` lanes,
 * in px, or null for a row with one lane, which keeps its classic classes.
 */
export function laneBlockPosition(
  lane: number,
  laneCount: number,
): { top: number; height: number } | null {
  if (laneCount <= 1) return null;
  return {
    top: LANE_INSET_PX + lane * (LANE_BLOCK_HEIGHT_PX + LANE_GAP_PX),
    height: LANE_BLOCK_HEIGHT_PX,
  };
}

class MinHeap<T> {
  private readonly items: T[] = [];
  private readonly compare: (a: T, b: T) => number;

  constructor(compare: (a: T, b: T) => number) {
    this.compare = compare;
  }

  get size(): number {
    return this.items.length;
  }

  peek(): T {
    return this.items[0];
  }

  push(value: T): void {
    const a = this.items;
    a.push(value);
    let i = a.length - 1;
    while (i > 0) {
      const parent = (i - 1) >> 1;
      if (this.compare(a[i], a[parent]) >= 0) break;
      [a[i], a[parent]] = [a[parent], a[i]];
      i = parent;
    }
  }

  pop(): T {
    const a = this.items;
    const top = a[0];
    const last = a.pop() as T;
    if (a.length > 0) {
      a[0] = last;
      let i = 0;
      for (;;) {
        const l = 2 * i + 1;
        const r = l + 1;
        let m = i;
        if (l < a.length && this.compare(a[l], a[m]) < 0) m = l;
        if (r < a.length && this.compare(a[r], a[m]) < 0) m = r;
        if (m === i) break;
        [a[i], a[m]] = [a[m], a[i]];
        i = m;
      }
    }
    return top;
  }
}

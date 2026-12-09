import { describe, expect, it } from "vitest";

import {
  LANE_BLOCK_HEIGHT_PX,
  LANE_INSET_PX,
  MIN_BLOCK_WIDTH_PCT,
  SINGLE_LANE_MIN_HEIGHT_PX,
  assignLanes,
  calendarBlockExtent,
  laneBlockPosition,
  laneRowMinHeightPx,
  type LaneItem,
} from "@/lib/calendarLanes";

const MIN = 60_000;
const HOUR = 60 * MIN;
const DAY = 24 * HOUR;

// An instant that is not a round number of anything, so no test passes on a
// lucky alignment of the range with the block times.
const RANGE_START = Date.UTC(2026, 11, 6, 7, 13, 17, 431);
const VIEWS = {
  day: RANGE_START + DAY,
  week: RANGE_START + 7 * DAY,
  month: RANGE_START + 31 * DAY,
} as const;

function iso(ms: number): string {
  return new Date(ms).toISOString();
}

/** A row's lane items, built through the same extent the page draws. */
function itemsFor(
  blocks: Array<[id: string, startMs: number, endMs: number]>,
  rangeEnd: number = VIEWS.week,
): LaneItem[] {
  return blocks.map(([id, s, e]) => {
    const x = calendarBlockExtent(iso(s), iso(e), RANGE_START, rangeEnd);
    return { id, startMs: x.startMs, endMs: x.endMs };
  });
}

function lanesById(items: LaneItem[]): Record<string, number> {
  const { lanes } = assignLanes(items);
  return Object.fromEntries(items.map((it, i) => [it.id, lanes[i]]));
}

function intersects(a: LaneItem, b: LaneItem): boolean {
  return a.startMs < b.endMs && b.startMs < a.endMs;
}

/** The most items intersecting at one instant (an end at t does not meet a start at t). */
function maxDepth(items: LaneItem[]): number {
  const events: Array<[number, number]> = [];
  for (const it of items) {
    events.push([it.startMs, 1], [it.endMs, -1]);
  }
  events.sort((p, q) => p[0] - q[0] || p[1] - q[1]);
  let depth = 0;
  let best = 0;
  for (const [, d] of events) {
    depth += d;
    best = Math.max(best, depth);
  }
  return best;
}

function mulberry32(seed: number) {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

/** Checks the invariant, the lowest-lane rule, and optimality for one row. */
function checkLayout(items: LaneItem[], extentsPct: Array<[number, number]>) {
  const { lanes, laneCount } = assignLanes(items);
  expect(lanes).toHaveLength(items.length);
  for (let i = 0; i < items.length; i++) {
    expect(lanes[i]).toBeGreaterThanOrEqual(0);
    expect(lanes[i]).toBeLessThan(laneCount);
    for (let j = i + 1; j < items.length; j++) {
      if (lanes[i] !== lanes[j]) continue;
      // No two blocks in one lane intersect, as instants...
      expect(intersects(items[i], items[j]), `${items[i].id} and ${items[j].id}`).toBe(false);
      // ...and as the percents the page draws (rounding allowed at a shared edge).
      const [li, wi] = extentsPct[i];
      const [lj, wj] = extentsPct[j];
      const apart = li + wi <= lj + 1e-9 || lj + wj <= li + 1e-9;
      expect(apart, `${items[i].id} and ${items[j].id} drawn`).toBe(true);
    }
    // Each block takes the lowest lane not held by a block it intersects.
    for (let lower = 0; lower < lanes[i]; lower++) {
      const held = items.some((other, k) => lanes[k] === lower && intersects(other, items[i]));
      expect(held, `${items[i].id} skipped free lane ${lower}`).toBe(true);
    }
  }
  // The fewest lanes any layout can use.
  expect(laneCount).toBe(Math.max(maxDepth(items), 1));
}

describe("calendarBlockExtent", () => {
  it("draws a block from its start for its duration, in percent of the range", () => {
    const x = calendarBlockExtent(
      iso(RANGE_START + DAY),
      iso(RANGE_START + DAY + 7 * HOUR),
      RANGE_START,
      VIEWS.week,
    );
    expect(x.leftPct).toBe(((DAY) / (7 * DAY)) * 100);
    expect(x.widthPct).toBe(((7 * HOUR) / (7 * DAY)) * 100);
    expect(x.startMs).toBe(RANGE_START + DAY);
    expect(x.endMs).toBe(RANGE_START + DAY + 7 * HOUR);
  });

  it("clamps a block that starts before or ends after the range", () => {
    const x = calendarBlockExtent(
      iso(RANGE_START - DAY),
      iso(VIEWS.week + DAY),
      RANGE_START,
      VIEWS.week,
    );
    expect(x.leftPct).toBe(0);
    expect(x.widthPct).toBe(100);
    expect(x.startMs).toBe(RANGE_START);
    expect(x.endMs).toBe(VIEWS.week);
  });

  it("draws a very short block at the minimum width, and its extent says so", () => {
    const s = RANGE_START + DAY;
    const x = calendarBlockExtent(iso(s), iso(s + MIN), RANGE_START, VIEWS.week);
    expect(MIN_BLOCK_WIDTH_PCT).toBe(0.5);
    expect(x.widthPct).toBe(0.5);
    expect(x.startMs).toBe(s);
    expect(x.endMs).toBe(s + (7 * DAY * 0.5) / 100);
    // A block wider than the minimum keeps its own width and end.
    const y = calendarBlockExtent(iso(s), iso(s + 2 * HOUR), RANGE_START, VIEWS.week);
    expect(y.widthPct).toBeGreaterThan(0.5);
    expect(y.endMs).toBe(s + 2 * HOUR);
  });

  it("a block starting in the last 0.25% of the week is drawn ending at the track's right edge", () => {
    // 0.5% of a week is 50.4 minutes; a one-minute block 10 minutes before the
    // end would start at 99.9008% and, at the minimum width, end past 100%.
    const s = VIEWS.week - 10 * MIN;
    const x = calendarBlockExtent(iso(s), iso(s + MIN), RANGE_START, VIEWS.week);
    expect(x.widthPct).toBe(0.5);
    expect(x.leftPct).toBe(99.5);
    expect(x.leftPct + x.widthPct).toBe(100);
    expect(x.startMs).toBe(VIEWS.week - 3_024_000);
    expect(x.endMs).toBe(VIEWS.week);
  });

  // The minimum width's share of each view, in ms (0.5% is 1/200 of the range):
  // 7.2 minutes of a day, 50.4 of a week, 223.2 of a 31-day month.
  const FLOOR_MS = { day: 432_000, week: 3_024_000, month: 13_392_000 } as const;

  it("a block the minimum width would carry past the end is drawn ending at it, in every view", () => {
    for (const view of ["day", "week", "month"] as const) {
      const rangeEnd = VIEWS[view];
      const floor = FLOOR_MS[view];
      // Starts in the last 0.25%, the last 0.5%, exactly at the end, and after it;
      // short, zero-length, and running past the end.
      const cases: Array<[label: string, s: number, e: number]> = [
        ["last quarter percent", rangeEnd - floor / 4, rangeEnd - floor / 8],
        ["last half percent", rangeEnd - floor / 2 - 1, rangeEnd - floor / 2],
        ["zero-length near the end", rangeEnd - floor / 3, rangeEnd - floor / 3],
        ["runs past the end", rangeEnd - floor / 4, rangeEnd + DAY],
        ["starts exactly at the end", rangeEnd, rangeEnd + HOUR],
        ["starts after the end", rangeEnd + HOUR, rangeEnd + 2 * HOUR],
        ["starts exactly one floor before the end", rangeEnd - floor, rangeEnd - floor + MIN / 60],
      ];
      for (const [label, s, e] of cases) {
        const x = calendarBlockExtent(iso(s), iso(e), RANGE_START, rangeEnd);
        expect([label, view, x]).toEqual([
          label,
          view,
          { leftPct: 99.5, widthPct: 0.5, startMs: rangeEnd - floor, endMs: rangeEnd },
        ]);
      }
    }
  });

  it("a short block one millisecond clear of the last floor width keeps its own start", () => {
    const s = VIEWS.week - FLOOR_MS.week - 1;
    const x = calendarBlockExtent(iso(s), iso(s + MIN), RANGE_START, VIEWS.week);
    expect(x.startMs).toBe(s);
    expect(x.endMs).toBe(VIEWS.week - 1);
    expect(x.widthPct).toBe(0.5);
    expect(x.leftPct).toBeCloseTo(99.5 - 100 / (7 * DAY), 12);
    expect(x.leftPct).toBeLessThan(99.5);
  });

  it("a block that starts before the range and ends inside it, short or zero-length, is drawn from the left edge", () => {
    for (const view of ["day", "week", "month"] as const) {
      const floor = FLOOR_MS[view];
      for (const e of [RANGE_START + MIN / 60, RANGE_START, RANGE_START - HOUR]) {
        const x = calendarBlockExtent(iso(RANGE_START - DAY), iso(e), RANGE_START, VIEWS[view]);
        expect(x).toEqual({ leftPct: 0, widthPct: 0.5, startMs: RANGE_START, endMs: RANGE_START + floor });
      }
    }
  });

  it("a block whose end does not parse keeps its start as its left, as before the move to the edge", () => {
    for (const s of [RANGE_START + DAY, VIEWS.week - MIN]) {
      const x = calendarBlockExtent(iso(s), "not a time", RANGE_START, VIEWS.week);
      expect(x.leftPct).toBe(((s - RANGE_START) / (7 * DAY)) * 100);
      expect(Number.isNaN(x.widthPct)).toBe(true);
      expect(Number.isNaN(x.endMs)).toBe(true);
    }
  });

  it("a zero-length block inside the range is drawn at the minimum width from its start", () => {
    const s = RANGE_START + 2 * DAY;
    const x = calendarBlockExtent(iso(s), iso(s), RANGE_START, VIEWS.week);
    expect(x).toEqual({ leftPct: (2 / 7) * 100, widthPct: 0.5, startMs: s, endMs: s + FLOOR_MS.week });
  });

  it("a long block that runs past the end keeps its start and ends exactly at the right edge", () => {
    const s = VIEWS.week - 2 * HOUR;
    const x = calendarBlockExtent(iso(s), iso(VIEWS.week + DAY), RANGE_START, VIEWS.week);
    expect(x.startMs).toBe(s);
    expect(x.endMs).toBe(VIEWS.week);
    expect(x.leftPct).toBeCloseTo((166 / 168) * 100, 12);
    expect(x.widthPct).toBeCloseTo((2 / 168) * 100, 12);
    expect(x.leftPct + x.widthPct).toBeLessThanOrEqual(100);
  });

  it("every block lies inside the track and its instants are its percents, over a grid of starts and lengths in every view", () => {
    for (const view of ["day", "week", "month"] as const) {
      const rangeEnd = VIEWS[view];
      const rangeMs = rangeEnd - RANGE_START;
      const floor = FLOOR_MS[view];
      const lengths = [0, 1, MIN, floor / 2, floor - 1, floor, floor + 1, rangeMs / 7, rangeMs / 2, rangeMs * 2];
      // Starts across the whole range and a little either side, densely in the
      // first and last two floor widths; some an odd millisecond off the grid.
      const starts: number[] = [];
      for (let k = -20; k <= 220; k++) starts.push(RANGE_START + Math.round((rangeMs * k) / 200) + (k % 3));
      for (let k = -40; k <= 40; k++) {
        starts.push(rangeEnd + Math.round((floor * k) / 20), RANGE_START + Math.round((floor * k) / 20));
      }
      for (const s of starts) {
        for (const len of lengths) {
          const e = s + len;
          const x = calendarBlockExtent(iso(s), iso(e), RANGE_START, rangeEnd);
          const where = `${view} start ${s - RANGE_START} length ${len}`;
          // Inside the track, at least the minimum width, at most the whole track.
          expect(x.leftPct, where).toBeGreaterThanOrEqual(0);
          expect(x.leftPct + x.widthPct, where).toBeLessThanOrEqual(100);
          expect(x.widthPct, where).toBeGreaterThanOrEqual(MIN_BLOCK_WIDTH_PCT);
          expect(x.widthPct, where).toBeLessThanOrEqual(100);
          // The instants the packer compares are the drawn percents.
          expect(x.startMs, where).toBeGreaterThanOrEqual(RANGE_START);
          expect(x.endMs, where).toBeLessThanOrEqual(rangeEnd);
          expect(((x.startMs - RANGE_START) / rangeMs) * 100, where).toBeCloseTo(x.leftPct, 9);
          expect(((x.endMs - x.startMs) / rangeMs) * 100, where).toBeCloseTo(x.widthPct, 9);
          // A block moves only when the minimum width would carry it past the end,
          // and then it ends at the end.
          const drawnStart = Math.max(s, RANGE_START);
          if (drawnStart + floor > rangeEnd) {
            expect(x.endMs, where).toBe(rangeEnd);
            expect(x.leftPct, where).toBe(99.5);
          } else {
            expect(x.startMs, where).toBe(drawnStart);
          }
        }
      }
    }
  });

  it("the extent in ms is the drawn percent scaled by the range, in every view", () => {
    const rand = mulberry32(1903);
    for (const rangeEnd of Object.values(VIEWS)) {
      const rangeMs = rangeEnd - RANGE_START;
      for (let n = 0; n < 200; n++) {
        const s = RANGE_START + Math.floor(rand() * rangeMs * 1.2) - rangeMs * 0.1;
        const e = s + Math.floor(rand() * rand() * rangeMs * 0.3);
        const x = calendarBlockExtent(iso(s), iso(e), RANGE_START, rangeEnd);
        expect((x.startMs - RANGE_START) / rangeMs * 100).toBeCloseTo(x.leftPct, 9);
        expect((x.endMs - x.startMs) / rangeMs * 100).toBeCloseTo(x.widthPct, 9);
      }
    }
  });
});

describe("assignLanes", () => {
  it("an empty row needs one lane", () => {
    expect(assignLanes([])).toEqual({ lanes: [], laneCount: 1 });
  });

  it("one block takes lane 0", () => {
    expect(assignLanes(itemsFor([["a", RANGE_START + HOUR, RANGE_START + 3 * HOUR]]))).toEqual({
      lanes: [0],
      laneCount: 1,
    });
  });

  it("two equal ranges take two lanes, the lower id on top, whatever the input order", () => {
    const s = RANGE_START + DAY;
    const ab = itemsFor([
      ["a", s, s + HOUR],
      ["b", s, s + HOUR],
    ]);
    expect(assignLanes(ab)).toEqual({ lanes: [0, 1], laneCount: 2 });
    expect(assignLanes([ab[1], ab[0]])).toEqual({ lanes: [1, 0], laneCount: 2 });
  });

  it("two blocks with one start take two lanes, the earlier end on top, whatever the input order", () => {
    // The ids would put "a" first; the end tiebreak, which comes before the id,
    // puts the shorter block "b" in lane 0.
    const s = RANGE_START + DAY;
    const ab = itemsFor([
      ["a", s, s + 10 * HOUR],
      ["b", s, s + 5 * HOUR],
    ]);
    expect(assignLanes(ab)).toEqual({ lanes: [1, 0], laneCount: 2 });
    expect(assignLanes([ab[1], ab[0]])).toEqual({ lanes: [0, 1], laneCount: 2 });
  });

  it("a block whose time does not parse stays in lane 0 and holds no lane", () => {
    const s = RANGE_START + DAY;
    const good = itemsFor([
      ["a", s, s + 4 * HOUR],
      ["b", s + HOUR, s + 3 * HOUR],
    ]);
    const badStart = calendarBlockExtent("not a time", iso(s + 2 * HOUR), RANGE_START, VIEWS.week);
    const badEnd = calendarBlockExtent(iso(s), "not a time", RANGE_START, VIEWS.week);
    expect(Number.isFinite(badStart.startMs)).toBe(false);
    expect(Number.isFinite(badEnd.endMs)).toBe(false);
    for (const bad of [badStart, badEnd]) {
      const item = { id: "0", startMs: bad.startMs, endMs: bad.endMs };
      // Alone, and first in the order (its id sorts first), it adds no lane.
      expect(assignLanes([item])).toEqual({ lanes: [0], laneCount: 1 });
      expect(assignLanes([item, good[0]])).toEqual({ lanes: [0, 0], laneCount: 1 });
      // Among overlapping blocks, they lay out as they would without it.
      expect(assignLanes([good[1], item, good[0]])).toEqual({ lanes: [1, 0, 0], laneCount: 2 });
    }
  });

  it("a partial overlap takes two lanes, the earlier start on top", () => {
    const s = RANGE_START + DAY;
    const items = itemsFor([
      ["late", s + 2 * HOUR, s + 6 * HOUR],
      ["early", s, s + 4 * HOUR],
    ]);
    expect(lanesById(items)).toEqual({ early: 0, late: 1 });
    expect(assignLanes(items).laneCount).toBe(2);
  });

  it("three blocks over one instant take three lanes", () => {
    const s = RANGE_START + DAY;
    const items = itemsFor([
      ["c", s + 2 * HOUR, s + 5 * HOUR],
      ["a", s, s + 4 * HOUR],
      ["b", s + HOUR, s + 3 * HOUR],
    ]);
    expect(lanesById(items)).toEqual({ a: 0, b: 1, c: 2 });
    expect(assignLanes(items).laneCount).toBe(3);
  });

  it("a chain (A meets B, B meets C, A misses C) takes two lanes, not three", () => {
    const s = RANGE_START + DAY;
    const items = itemsFor([
      ["A", s, s + 10 * HOUR],
      ["C", s + 12 * HOUR, s + 20 * HOUR],
      ["B", s + 5 * HOUR, s + 15 * HOUR],
    ]);
    expect(lanesById(items)).toEqual({ A: 0, B: 1, C: 0 });
    expect(assignLanes(items).laneCount).toBe(2);
  });

  it("blocks whose times only touch share a lane, in every view", () => {
    // In each view the block is wider than the minimum, so its drawn end is its end.
    const cases: Array<[number, number]> = [
      [VIEWS.day, HOUR],
      [VIEWS.week, 3 * HOUR],
      [VIEWS.month, DAY],
    ];
    for (const [rangeEnd, len] of cases) {
      const s = RANGE_START + 3 * HOUR + 17;
      const items = itemsFor(
        [
          ["a", s, s + len],
          ["b", s + len, s + 2 * len],
          ["c", s + 2 * len, s + 3 * len],
        ],
        rangeEnd,
      );
      expect(assignLanes(items)).toEqual({ lanes: [0, 0, 0], laneCount: 1 });
    }
  });

  it("touching blocks at arbitrary instants never cross by a rounding error", () => {
    const rand = mulberry32(42);
    for (const rangeEnd of Object.values(VIEWS)) {
      const rangeMs = rangeEnd - RANGE_START;
      const minMs = (rangeMs * MIN_BLOCK_WIDTH_PCT) / 100;
      for (let n = 0; n < 500; n++) {
        const s = RANGE_START + Math.floor(rand() * rangeMs * 0.5);
        const mid = s + Math.ceil(minMs) + Math.floor(rand() * rangeMs * 0.2);
        const e = mid + Math.ceil(minMs) + Math.floor(rand() * rangeMs * 0.2);
        const items = itemsFor(
          [
            ["a", s, mid],
            ["b", mid, e],
          ],
          rangeEnd,
        );
        expect(assignLanes(items).laneCount).toBe(1);
      }
    }
  });

  it("two short blocks that miss in time but meet at the minimum width take two lanes", () => {
    // 0.5% of a week is 50.4 minutes: one-minute blocks 30 minutes apart meet on
    // screen in the week view, and lie apart in the day view (0.5% is 7.2 minutes).
    // Both start inside the day view, so neither is moved in from its end (#1919).
    const s = RANGE_START + 6 * HOUR;
    const blocks: Array<[string, number, number]> = [
      ["a", s, s + MIN],
      ["b", s + 30 * MIN, s + 31 * MIN],
    ];
    expect(assignLanes(itemsFor(blocks, VIEWS.week))).toEqual({ lanes: [0, 1], laneCount: 2 });
    expect(assignLanes(itemsFor(blocks, VIEWS.day))).toEqual({ lanes: [0, 0], laneCount: 1 });
    // Exactly the minimum width apart, they touch on screen and share a lane.
    const apart: Array<[string, number, number]> = [
      ["a", s, s + MIN],
      ["b", s + (7 * DAY * 0.5) / 100, s + (7 * DAY * 0.5) / 100 + MIN],
    ];
    expect(assignLanes(itemsFor(apart, VIEWS.week)).laneCount).toBe(1);
  });

  it("two short blocks both in the last 0.5% are drawn at one place and take two lanes, in every view", () => {
    for (const rangeEnd of Object.values(VIEWS)) {
      const floor = (rangeEnd - RANGE_START) / 200;
      const blocks: Array<[string, number, number]> = [
        ["a", rangeEnd - floor / 2, rangeEnd - floor / 2 + 1],
        ["b", rangeEnd - floor / 8, rangeEnd - floor / 8],
      ];
      const pct = blocks.map(([, s, e]) => {
        const x = calendarBlockExtent(iso(s), iso(e), RANGE_START, rangeEnd);
        return [x.leftPct, x.widthPct];
      });
      expect(pct).toEqual([
        [99.5, 0.5],
        [99.5, 0.5],
      ]);
      expect(assignLanes(itemsFor(blocks, rangeEnd))).toEqual({ lanes: [0, 1], laneCount: 2 });
    }
  });

  it("a block near the end meets what it is drawn over, not what its own times cover", () => {
    // The tail is a minute long, 10 minutes before the end of the week: drawn
    // over the last 50.4 minutes. A block ending 40 minutes before the end
    // misses its times but meets its drawn extent; one ending exactly 50.4
    // minutes before the end only touches it.
    const end = VIEWS.week;
    const tail: [string, number, number] = ["tail", end - 10 * MIN, end - 9 * MIN];
    expect(assignLanes(itemsFor([["before", end - 3 * HOUR, end - 40 * MIN], tail]))).toEqual({
      lanes: [0, 1],
      laneCount: 2,
    });
    expect(assignLanes(itemsFor([["before", end - 3 * HOUR, end - 3_024_000], tail]))).toEqual({
      lanes: [0, 0],
      laneCount: 1,
    });
  });

  it("rows crowded into the last two floor widths keep the invariant as drawn, in every view", () => {
    const rand = mulberry32(1919);
    for (const rangeEnd of Object.values(VIEWS)) {
      const floor = (rangeEnd - RANGE_START) / 200;
      for (let trial = 0; trial < 150; trial++) {
        const raw: Array<[string, number, number]> = [];
        const n = 1 + Math.floor(rand() * 12);
        for (let k = 0; k < n; k++) {
          const s = rangeEnd - Math.floor(rand() * 2 * floor);
          raw.push([`r${k}`, s, s + Math.floor(rand() * rand() * floor * 3)]);
        }
        const pct = raw.map(([, s, e]) => {
          const x = calendarBlockExtent(iso(s), iso(e), RANGE_START, rangeEnd);
          expect(x.leftPct + x.widthPct).toBeLessThanOrEqual(100);
          return [x.leftPct, x.widthPct] as [number, number];
        });
        checkLayout(itemsFor(raw, rangeEnd), pct);
      }
    }
  });

  it("a freed lane is reused lowest first, not the one freed first", () => {
    const s = RANGE_START + DAY;
    const items = itemsFor([
      ["a", s, s + 4 * HOUR],
      ["b", s + HOUR, s + 2 * HOUR],
      ["c", s + HOUR, s + 20 * HOUR],
      ["e", s + 5 * HOUR, s + 8 * HOUR],
      ["f", s + 5 * HOUR, s + 9 * HOUR],
    ]);
    // At 5h lanes 0 (a, ended 4h) and 1 (b, ended 2h) are free, lane 2 (c) is
    // not: e takes lane 0, the lowest, though lane 1 was freed first; f takes 1.
    expect(lanesById(items)).toEqual({ a: 0, b: 1, c: 2, e: 0, f: 1 });
    expect(assignLanes(items).laneCount).toBe(3);
  });

  it("random rows: no two blocks in one lane intersect, lanes are lowest-free, and the count is optimal", () => {
    const rand = mulberry32(7);
    for (const rangeEnd of Object.values(VIEWS)) {
      const rangeMs = rangeEnd - RANGE_START;
      for (let trial = 0; trial < 150; trial++) {
        const n = Math.floor(rand() * 40);
        const raw: Array<[string, number, number]> = [];
        for (let k = 0; k < n; k++) {
          // Starts on a coarse grid so equal starts and touching ends occur; some
          // blocks are far below the minimum width, some reach past the range.
          const s = RANGE_START - rangeMs * 0.05 + Math.floor(rand() * 40) * (rangeMs / 32);
          const len = rand() < 0.3 ? Math.floor(rand() * MIN * 5) : Math.floor(rand() * 8) * (rangeMs / 32);
          raw.push([`r${Math.floor(rand() * 1e6)}-${k}`, s, s + len]);
        }
        const items = itemsFor(raw, rangeEnd);
        const pct = raw.map(([, s, e]) => {
          const x = calendarBlockExtent(iso(s), iso(e), RANGE_START, rangeEnd);
          return [x.leftPct, x.widthPct] as [number, number];
        });
        checkLayout(items, pct);
        // The same row in another order lays out the same.
        const shuffled = [...items];
        for (let i = shuffled.length - 1; i > 0; i--) {
          const j = Math.floor(rand() * (i + 1));
          [shuffled[i], shuffled[j]] = [shuffled[j], shuffled[i]];
        }
        expect(lanesById(shuffled)).toEqual(lanesById(items));
      }
    }
  });

  it("a row of 3000 blocks keeps the invariant and the optimal count", () => {
    const rand = mulberry32(3000);
    const items: LaneItem[] = [];
    for (let k = 0; k < 3000; k++) {
      const s = RANGE_START + Math.floor(rand() * 7 * DAY);
      items.push({ id: `x${k}`, startMs: s, endMs: s + 1 + Math.floor(rand() * 6 * HOUR) });
    }
    const { lanes, laneCount } = assignLanes(items);
    expect(laneCount).toBe(maxDepth(items));
    // Within each lane, sorted by start, each block ends at or before the next starts.
    const byLane = new Map<number, LaneItem[]>();
    items.forEach((it, i) => byLane.set(lanes[i], [...(byLane.get(lanes[i]) ?? []), it]));
    for (const laneItems of byLane.values()) {
      laneItems.sort((a, b) => a.startMs - b.startMs);
      for (let i = 1; i < laneItems.length; i++) {
        expect(laneItems[i - 1].endMs).toBeLessThanOrEqual(laneItems[i].startMs);
      }
    }
  });
});

describe("row geometry", () => {
  it("a row with one lane keeps the classic 40 px track and its class-based block", () => {
    expect(SINGLE_LANE_MIN_HEIGHT_PX).toBe(40);
    expect(laneRowMinHeightPx(1)).toBe(40);
    expect(laneRowMinHeightPx(0)).toBe(40);
    expect(laneBlockPosition(0, 1)).toBeNull();
  });

  it("a row grows by one 36 px block and a 4 px gap per lane", () => {
    expect(laneRowMinHeightPx(2)).toBe(84);
    expect(laneRowMinHeightPx(3)).toBe(124);
    expect(laneBlockPosition(0, 2)).toEqual({ top: 4, height: 36 });
    expect(laneBlockPosition(1, 2)).toEqual({ top: 44, height: 36 });
    expect(laneBlockPosition(2, 3)).toEqual({ top: 84, height: 36 });
  });

  it("lanes never overlap vertically and the last ends one inset above the row's bottom", () => {
    for (let n = 2; n <= 12; n++) {
      for (let lane = 0; lane < n; lane++) {
        const p = laneBlockPosition(lane, n)!;
        expect(p.height).toBe(LANE_BLOCK_HEIGHT_PX);
        if (lane > 0) {
          const above = laneBlockPosition(lane - 1, n)!;
          expect(above.top + above.height).toBeLessThan(p.top);
        }
      }
      const last = laneBlockPosition(n - 1, n)!;
      expect(last.top + last.height + LANE_INSET_PX).toBe(laneRowMinHeightPx(n));
      expect(laneBlockPosition(0, n)!.top).toBe(LANE_INSET_PX);
    }
  });
});

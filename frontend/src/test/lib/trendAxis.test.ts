import { describe, expect, it } from "vitest";
import { trendAxis, trendAxisLabel } from "@/lib/trendAxis";

// The daily trend chart's gridlines (ReportingPage `DailyTrendChart`) were
// labeled `(max * frac).toFixed(0)`, so a largest bar of 1 read 0, 1, 1 and an
// odd one put a rounded number on the midline and the top line.
describe("trendAxis", () => {
  it.each([
    [1, ["0", "0.5", "1"]],
    [7.3, ["0", "5", "10"]],
    [7, ["0", "5", "10"]],
    [4, ["0", "2", "4"]],
    [3, ["0", "2", "4"]],
    [5, ["0", "2.5", "5"]],
    [40, ["0", "20", "40"]],
    [0.3, ["0", "0.2", "0.4"]],
    [0.05, ["0", "0.025", "0.05"]],
    [1234, ["0", "1000", "2000"]],
    // The step floating point puts a hair under half the largest bar (10 ** -5
    // times 5 is a hair under 5e-5) still counts, so the axis is not doubled.
    [0.0001, ["0", "0.00005", "0.0001"]],
    [0.0002, ["0", "0.0001", "0.0002"]],
    [0.0004, ["0", "0.0002", "0.0004"]],
    [0, ["0", "0.5", "1"]],
    [Number.NaN, ["0", "0.5", "1"]],
    [-3, ["0", "0.5", "1"]],
  ])("labels a largest bar of %s as %j", (max, labels) => {
    expect(trendAxis(max).lines.map((l) => l.label)).toEqual(labels);
  });

  it("puts each line at its own exact value, the midline at half the top, every bar under the top, and no two labels alike", () => {
    for (let max = 0.01; max < 5000; max *= 1.37) {
      const { top, lines } = trendAxis(max);
      expect(top).toBeGreaterThanOrEqual(max);
      // The top is never more than five times the largest bar's half, so a
      // bar is not drawn as a sliver.
      expect(top).toBeLessThanOrEqual(max * 5);
      expect(lines.map((l) => l.value)).toEqual([0, top / 2, top]);
      for (const line of lines) expect(Number(line.label)).toBeCloseTo(line.value, 9);
      expect(new Set(lines.map((l) => l.label)).size).toBe(3);
    }
  });

  it("writes a label with no trailing zeros or floating point noise", () => {
    expect(trendAxisLabel(0.1 + 0.2)).toBe("0.3");
    expect(trendAxisLabel(2.5)).toBe("2.5");
    expect(trendAxisLabel(20)).toBe("20");
  });
});

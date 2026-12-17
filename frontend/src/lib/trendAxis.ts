/**
 * The value axis of the Utilization Report's daily trend chart: a baseline at
 * 0, a midline, and a top line, each labeled with the value it sits at.
 *
 * The step between lines is the smallest "nice" number (1, 2, 2.5, or 5 times
 * a power of ten) that is at least half the largest bar, and the top is two
 * steps, so every bar fits under the top line and each label is the exact
 * value of its line, never a rounded one. A window whose largest bar is 0 or
 * not a positive finite number draws the axis for 1 hour.
 */

const NICE_MULTIPLIERS = [1, 2, 2.5, 5, 10];

export interface TrendAxis {
  /** The value of the top line; bars are drawn as a share of it. */
  top: number;
  /** The baseline, the midline, and the top line: value and label, bottom up. */
  lines: { value: number; label: string }[];
}

function niceStepAtLeast(value: number): number {
  const power = 10 ** Math.floor(Math.log10(value));
  for (const multiplier of NICE_MULTIPLIERS) {
    const step = multiplier * power;
    // A step that floating point puts a hair under the value still counts.
    if (step >= value * (1 - 1e-9)) return step;
  }
  return 10 * power;
}

/** A line's label: the value with no trailing zeros, at most six significant digits. */
export function trendAxisLabel(value: number): string {
  return String(Number(value.toPrecision(6)));
}

export function trendAxis(maxHours: number): TrendAxis {
  const largest = Number.isFinite(maxHours) && maxHours > 0 ? maxHours : 1;
  const step = niceStepAtLeast(largest / 2);
  const top = 2 * step;
  return {
    top,
    lines: [0, step, top].map((value) => ({ value, label: trendAxisLabel(value) })),
  };
}

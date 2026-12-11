/**
 * The window bounds `POST /ai/generate` judges a generation window by (AI-GEN-1,
 * issue #1948), which are a reservation create's own (RES-CREATE-4, RES-CREATE-19,
 * RES-CREATE-5). The service reports them in `GET /ai/status` as
 * `generation_window`; the generate dialog refuses the same windows with the same
 * sentences before it sends one.
 */
import type { AIGenerationWindowBounds } from "@/types/ai.types";

/** RESERVATION_MAX_START_AHEAD_SECONDS as the refusal names it: whole days in days, else seconds. */
export function startAheadText(seconds: number): string {
  if (seconds % 86400 !== 0) return `${seconds}s`;
  const days = seconds / 86400;
  return days === 1 ? "1 day" : `${days} days`;
}

/**
 * The service's refusal of [start, end) judged at `now`, or null when it would take
 * the window. Checked in the service's order: an end not after the start, a start
 * more than the grace before now, a start later than now plus the ahead bound, then a
 * window longer than the cap; exactly each bound passes, and 0 disables the ahead
 * bound and the cap. Without `bounds` (status not read yet) only the order is
 * judged, and the service judges the rest.
 */
export function generationWindowRefusal(
  start: Date,
  end: Date,
  now: Date,
  bounds: AIGenerationWindowBounds | undefined,
): string | null {
  if (end.getTime() <= start.getTime()) return "End time must be after start time";
  if (!bounds) return null;
  const grace = bounds.start_grace_seconds;
  if (now.getTime() - start.getTime() > grace * 1000) {
    return `start_time is too far in the past (more than ${grace}s before now)`;
  }
  const ahead = bounds.max_start_ahead_seconds;
  if (ahead && start.getTime() - now.getTime() > ahead * 1000) {
    return `start_time is too far in the future (more than ${startAheadText(ahead)} after now)`;
  }
  const cap = bounds.max_duration_seconds;
  if (cap && end.getTime() - start.getTime() > cap * 1000) {
    return `reservation duration exceeds the maximum of ${cap}s`;
  }
  return null;
}
